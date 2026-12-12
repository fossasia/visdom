/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useEffect, useRef, useState } from 'react';

import { fetchMetricAlerts, updateMetricAlerts } from '../api/experimentsApi';

const CONDITIONS = {
  '>': 'is above',
  '<': 'is below',
  '==': 'equals',
  nan: 'is not a number',
  stalled: 'stops improving',
};
const NEEDS_THRESHOLD = ['>', '<', '=='];

const describeRule = (rule) =>
  NEEDS_THRESHOLD.includes(rule.condition)
    ? `${rule.condition} ${rule.threshold}`
    : rule.condition;

// The rule the form describes, or the reason it cannot be sent yet.
const buildRule = ({ metric, condition, threshold }) => {
  if (metric.trim() === '') return { error: 'Name the metric to watch.' };
  if (!NEEDS_THRESHOLD.includes(condition)) {
    return { alert: { metric, condition, for_steps: 1 } };
  }
  if (threshold.trim() === '' || !Number.isFinite(Number(threshold))) {
    return { error: 'Give the threshold as a number.' };
  }
  const text = `${condition} ${threshold.trim()}`;
  return { alert: { metric, condition: text, for_steps: 1 } };
};

function AlertsSection({ activeEnv, canWrite, envList, show }) {
  const [eid, setEid] = useState(activeEnv || envList[0] || 'main');
  const [rules, setRules] = useState(null);
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const [form, setForm] = useState({
    metric: '',
    condition: '>',
    threshold: '',
  });

  // The environment selected now, read when a write resolves, so an answer
  // for one environment is never shown under another.
  const eidRef = useRef(eid);
  useEffect(() => {
    eidRef.current = eid;
  }, [eid]);

  // Counts the writes that have succeeded. A read started before a write
  // can resolve after it; its list predates the write and must not replace
  // the list the write returned.
  const writes = useRef(0);

  useEffect(() => {
    setEid(activeEnv || envList[0] || 'main');
  }, [activeEnv, show]);

  // Reload the rules when the modal opens or the environment changes.
  useEffect(() => {
    if (!show) return undefined;
    let current = true;
    const readStartedAt = writes.current;
    setRules(null);
    setError('');
    fetchMetricAlerts(eid)
      .then(
        (list) => current && readStartedAt === writes.current && setRules(list)
      )
      .catch((err) => current && setError(err.message));
    return () => {
      current = false;
    };
  }, [eid, show]);

  // Every write answers with the environment's rules after the change. The
  // answer is applied only while that environment is still the one shown.
  const send = (body) => {
    const target = eid;
    setPending(true);
    setError('');
    updateMetricAlerts({ ...body, eid: target })
      .then((list) => {
        if (eidRef.current !== target) return;
        writes.current += 1;
        setRules(list);
      })
      .catch((err) => {
        if (eidRef.current === target) setError(err.message);
      })
      .finally(() => setPending(false));
  };

  const addRule = (ev) => {
    ev.preventDefault();
    const built = buildRule(form);
    if (built.error) return setError(built.error);
    send({ action: 'set', alert: built.alert });
  };

  const writable = canWrite && !pending;
  const field = (name) => ({
    disabled: !writable,
    value: form[name],
    onChange: (ev) => setForm({ ...form, [name]: ev.target.value }),
  });

  return (
    <div className="alerts-section">
      <hr className="env-modal-divider" />
      <span className="visdom-title">Manage Alerts</span>
      <br />
      Toast a notification when a metric meets a condition:
      <br />
      <select
        aria-label="Alert environment"
        className="form-control"
        disabled={pending}
        onChange={(ev) => setEid(ev.target.value)}
        value={eid}
      >
        {envList.map((env) => (
          <option key={env} value={env}>
            {env}
          </option>
        ))}
      </select>
      {error && <div className="alerts-error">{error}</div>}
      {rules && rules.length === 0 && (
        <div className="alerts-note">No alerts on this environment.</div>
      )}
      {rules && rules.length > 0 && (
        <ul className="alerts-list">
          {rules.map((rule) => (
            <li className="alerts-rule" key={`${rule.key}|${rule.condition}`}>
              <code>{rule.key}</code> {describeRule(rule)}
              <span className="alerts-note">
                fired {rule.fire_count}x, streak {rule.streak}/{rule.for_steps}
              </span>
              <button
                aria-label={`Remove alert ${rule.key} ${rule.condition}`}
                className="btn btn-default"
                disabled={!writable}
                onClick={() =>
                  send({
                    action: 'clear',
                    metric: rule.key,
                    condition: rule.condition,
                  })
                }
                type="button"
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}
      <form className="alerts-form" onSubmit={addRule}>
        <input
          aria-label="Alert metric"
          className="form-control"
          placeholder="metric"
          type="text"
          {...field('metric')}
        />
        <select
          aria-label="Alert condition"
          className="form-control"
          {...field('condition')}
        >
          {Object.entries(CONDITIONS).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
        {NEEDS_THRESHOLD.includes(form.condition) && (
          <input
            aria-label="Alert threshold"
            className="form-control"
            placeholder="threshold"
            type="text"
            {...field('threshold')}
          />
        )}
        <button className="btn btn-primary" disabled={!writable} type="submit">
          Add Alert
        </button>
      </form>
    </div>
  );
}

export default AlertsSection;

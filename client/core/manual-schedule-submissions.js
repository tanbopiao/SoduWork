/* Keep each unconfirmed manual run bound to the device, account, Hub and schedule that sent it. */
(function (global) {
  'use strict';

  async function confirmStarting(sendReceipt, runId, instanceId, conversationId) {
    let ack;
    try {
      try { ack = await sendReceipt(); }
      catch (error) {
        const cause = error?.code === 'RECEIPT_UNAVAILABLE' ? error.cause : error;
        if (!cause || cause.status || cause.connectivityHandled ||
            !(cause.code === 'BAD_JSON' || cause.code === 'ACK_RESPONSE_LOST' ||
              ['TypeError', 'TimeoutError', 'NetworkError', 'AbortError'].includes(cause.name))) return false;
        // Only repeat the metadata acknowledgement. No model call has been made.
        ack = await sendReceipt();
      }
    } catch (_) { return false; }
    return ack?.ok === true && ack.state === 'starting' && !ack.terminal && !ack.observeOnly && !ack.busy &&
      ack.scheduleRunId === runId && ack.instanceId === instanceId && ack.conversationId === conversationId;
  }

  function create({ automationOperationScope, assertAutomationScope, jfetch, runSchedule }) {
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
    const storageError = '无法保存或读取上次提交，请检查客户端存储后再试。';
    function keyFor(scope, sid) {
      return 'soduwork-manual-submission:' + scope.taskScope + ':' + encodeURIComponent(sid);
    }
    function read(key) {
      const value = localStorage.getItem(key);
      if (value === null) return null;
      const record = JSON.parse(value);
      if (!uuid.test(record?.submissionId) || typeof record.legacy !== 'boolean') throw Error(storageError);
      return record;
    }
    function storageAction(action) {
      try { return action(); }
      catch (_) { throw Object.assign(Error(storageError), { manualOutcome: 'blocked' }); }
    }
    function remove(key) {
      storageAction(() => localStorage.removeItem(key));
    }
    function save(key, value) {
      storageAction(() => {
        const serialized = JSON.stringify(value);
        localStorage.setItem(key, serialized);
        if (localStorage.getItem(key) !== serialized) throw Error(storageError);
      });
    }
    function reviewed(key) {
      return storageAction(() => {
        const rows = JSON.parse(localStorage.getItem(key + ':reviewed') || '[]');
        if (!Array.isArray(rows) || rows.some(row => !uuid.test(row?.submissionId) || !row.runId)) throw Error(storageError);
        return rows;
      });
    }
    async function underLock(key, action) {
      if (!global.navigator?.locks) throw Object.assign(Error(storageError), { manualOutcome: 'blocked' });
      let entered = false;
      try {
        return await global.navigator.locks.request(key, { ifAvailable: true }, lock => {
          entered = true;
          if (!lock) throw Object.assign(Error('正在处理这次提交，请稍后查看。'), { manualOutcome: 'blocked' });
          return action();
        });
      } catch (error) {
        if (entered) throw error;
        throw Object.assign(Error(storageError), { manualOutcome: 'blocked' });
      }
    }
    function confirmedRejection(error, id) {
      if (error.code === 'MANUAL_SUBMISSION_REJECTED') {
        return error.payload?.submissionId === id && !!error.payload?.scheduleRunId;
      }
      return error.status >= 400 && error.status < 500 && ![408, 499].includes(error.status);
    }
    function receipt(value, id, legacy) {
      const runId = value?.scheduleRunId || (legacy && value?.runId);
      if (!value || value.ok !== true || typeof runId !== 'string' || !runId.trim() ||
          (!legacy && (value.submissionId !== id || !['pending', 'accepted', 'failed'].includes(value.submissionState)))) {
        throw Error('服务返回的执行回执不完整');
      }
      return { ...value, scheduleRunId: runId };
    }
    return {
      manualScheduleSubmission(sid) {
        return storageAction(() => read(keyFor(automationOperationScope(), sid)));
      },
      reviewedManualScheduleSubmissions(sid) {
        return reviewed(keyFor(automationOperationScope(), sid));
      },
      async readReviewedManualSubmission(sid, id) {
        const scope = automationOperationScope();
        const entry = reviewed(keyFor(scope, sid)).find(row => row.submissionId === id);
        if (!entry) throw Error(storageError);
        const value = await jfetch('/schedules/' + encodeURIComponent(sid) + '/manual-submissions/' + id,
          { taskScope: scope.taskScope, cache: 'no-store' });
        assertAutomationScope(scope);
        const result = receipt(value, id, false);
        if (result.scheduleRunId !== entry.runId) throw Error('服务返回的执行回执不完整');
        return result;
      },
      async submitManualSchedule(sid, expectedId) {
        const scope = automationOperationScope(), key = keyFor(scope, sid);
        if (!scope.owner) throw Object.assign(Error('请先登录'), { manualOutcome: 'blocked' });
        if (!global.crypto?.randomUUID) throw Object.assign(Error(storageError), { manualOutcome: 'blocked' });
        return underLock(key, async () => {
          assertAutomationScope(scope);
          let record = storageAction(() => read(key));
          if ((record?.submissionId || '') !== expectedId) {
            throw Object.assign(Error('提交状态已更新，请查看当前操作。'), { manualOutcome: 'blocked' });
          }
          if (record?.legacy) return { legacyUnconfirmed: true };
          const recovering = !!record;
          const id = record?.submissionId || global.crypto.randomUUID();
          const path = '/schedules/' + encodeURIComponent(sid) + '/manual-submissions/' + id;
          let lookup, legacy = false, attempted = false;
          function settle(value, readOnly) {
            const result = receipt(value, id, legacy);
            if (record?.runId && record.runId !== result.scheduleRunId) throw Error('服务返回的执行回执不完整');
            if (result.submissionState === 'pending') {
              save(key, { submissionId: id, legacy: false, runId: result.scheduleRunId });
            } else {
              // The Hub has supplied the terminal receipt even if local cleanup fails.
              // A surviving marker keeps the next click in recovery mode.
              try { remove(key); } catch (_) {}
            }
            return readOnly || result.replayed ? { ...result, replayed: true, conversationInput: null } : result;
          }
          try {
            try {
              lookup = await jfetch(path, { taskScope: scope.taskScope, cache: 'no-store' });
            } catch (error) {
              // An older Hub can execute one deliberate click through /run, but cannot correlate a retry.
              if (error.status !== 404 || recovering) throw error;
              legacy = true;
            }
            assertAutomationScope(scope);
            if (!legacy) {
              if (lookup?.supported !== true || lookup.submissionId !== id) throw Error('服务返回的执行回执不完整');
              if (lookup.submissionState !== 'absent') return settle(lookup, true);
              if (record?.runId) throw Error('服务返回的执行回执不完整');
            }
            if (!record) {
              record = { submissionId: id, legacy };
              save(key, record);
            }
            // The versioned path cannot be mistaken for an unkeyed write during a rolling downgrade.
            const value = await runSchedule(sid, { instanceId: 'ui-' + global.crypto.randomUUID(),
              submissionId: legacy ? undefined : id, manualSubmission: true,
              onSend: () => { attempted = true; } });
            assertAutomationScope(scope);
            return settle(value, false);
          } catch (error) {
            if (error.code === 'STALE_TASK_SCOPE' || error.manualOutcome === 'blocked') throw error;
            const rejected = attempted && confirmedRejection(error, id);
            const originalRejected = error.code === 'MANUAL_SUBMISSION_REJECTED' && rejected;
            if (originalRejected || (!recovering && (!attempted || rejected))) {
              if (record) remove(key);
              error.manualOutcome = 'rejected';
            } else {
              error.manualOutcome = 'unconfirmed';
            }
            throw error;
          }
        });
      },
      async allowNewManualSubmission(sid, expectedId) {
        const scope = automationOperationScope(), key = keyFor(scope, sid);
        await underLock(key, () => {
          assertAutomationScope(scope);
          const record = storageAction(() => read(key));
          if (!record || record.submissionId !== expectedId || (!record.legacy && !record.runId)) return;
          if (record.runId) {
            const rows = reviewed(key);
            if (!rows.some(row => row.submissionId === expectedId)) save(key + ':reviewed',
              [...rows, { submissionId: expectedId, runId: record.runId }]);
          }
          remove(key);
        });
      },
    };
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = { confirmStarting };
  else global.SoduWorkManualSubmissions = { create, confirmStarting };
})(typeof window !== 'undefined' ? window : globalThis);

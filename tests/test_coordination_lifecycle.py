"""Regression tests for clocks, discovery and durable merge accounting.

Run with: source ./activate_project.sh; python -m unittest tests.test_coordination_lifecycle
All fixtures live in temporary directories; no model or MongoDB build runs.
"""

import json
import signal
import sys
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

EXP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EXP))

from agents.analyst import AnalystSession
from agents.orchestrator import AssignmentDecision
from analysis.candidates import build_local_leads
from config import Config
from coordination import gate_attempts, message_queue as mq, penalty_history as ph
from coordination.backlog import DONE, IN_PROGRESS, SKIPPED, TODO, Issue
from coordination.coordinator import Coordinator
from coordination.penalty_history import PenaltyHistory
from coordination.run_state import RunState


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        repo = self.root / 'repo'
        (repo / 'src').mkdir(parents=True)
        (repo / 'src' / 'a.cpp').write_text('int a;\n')
        self.cfg = Config(repo_root=repo, target_subdir='src',
                          work_root=self.root / 'work', run_id='lifecycle',
                          max_run_cost_usd=0, max_run_cost_cny=0)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.c = Coordinator(self.cfg, orchestrator=SimpleNamespace())
        self.cfg.run_results_path.mkdir(parents=True)
        self.c.baseline_penalty = 100.0
        self.c.current_penalty = 100.0
        self.c.history.start(100.0)
        self.c._measure = Mock(return_value=(80.0, {}, {}))

    def issue(self, iid='ISSUE-0001', status=IN_PROGRESS, owner='PROG_1', line=1):
        self.c.backlog.add_issue(Issue(
            id=iid, file_path='src/a.cpp', line=line, severity='high',
            issue_type='complexity', message='CCN=30', metric_values={'ccn': 30},
            status=status, assigned_to=owner if status == IN_PROGRESS else None,
        ))
        return iid

    def session(self, iid='ISSUE-0001', active=False):
        session = SimpleNamespace(assigned_issues=[iid], gate_active=Mock(return_value=active),
                                  reset_timeout_clock=Mock(), kill=Mock())
        self.c.programmer_sessions['PROG_1'] = session
        return session

    def gate(self, iid='ISSUE-0001', commit='abc', before=100.0, after=80.0, timestamp=None):
        record = dict(agent='PROG_1', issue_id=iid, outcome=gate_attempts.MERGED,
                      success=True, commit_hash=commit, penalty_before=before,
                      penalty_after=after, timestamp=timestamp or time.time())
        gate_attempts.append(self.cfg.run_results_path / self.cfg.gate_attempts_filename, record)
        return record

    def finished(self):
        self.c._apply_message(mq.Message('PROG_1', mq.PROGRAMMER_FINISHED, {'returncode': 0}))

    def analyst(self):
        session = AnalystSession('ANALYST_1', self.cfg, self.c.queue, self.root / 'analyst')
        self.c.analyst_sessions['ANALYST_1'] = session
        return session

    def leads(self, count=1):
        self.c.local_candidate_leads = build_local_leads([
            {'file': str(self.cfg.repo_root / 'src' / 'a.cpp'), 'line': i + 1,
             'name': f'fn{i}', 'ccn': 30, 'nloc': 50, 'param': 1}
            for i in range(count)
        ], target=self.cfg.repo_root / 'src', thresholds=self.cfg.thresholds,
           weights=self.cfg.weights)
        return self.c.local_candidate_leads

    def test_dispatch_clears_old_clock_before_future_is_published(self):
        session = self.analyst()
        session.started_at = time.time() - 28000
        session.process = SimpleNamespace(kill=Mock())
        old_process = session.process
        self.c.empty_analyst_scans = self.cfg.empty_scan_limit
        self.leads()
        future = Future()
        def submit(*args):
            self.assertEqual(session.runtime_sec(), 0)
            self.assertIsNone(session.process)
            return future
        self.c.analyst_pool = SimpleNamespace(submit=submit)
        self.assertTrue(self.c._apply_dispatch(
            AssignmentDecision(dispatch_analysts=['ANALYST_1']), [], ['ANALYST_1']))
        self.c._check_analyst_timeouts()
        self.assertFalse(session.aborted)
        old_process.kill.assert_not_called()
        self.assertEqual(session.dispatch_id, 1)

    def test_stop_during_reset_does_not_launch_an_agent(self):
        session = self.analyst()
        session.prepare_dispatch()
        with patch('agents.analyst.reset_worktree', side_effect=lambda *args: session.kill()), \
                patch.object(session, '_start') as start:
            session.run([])
        start.assert_not_called()

    def test_timeout_is_not_an_empty_scan(self):
        session = self.analyst()
        session.started_at = time.time() - 901
        session.process = SimpleNamespace(kill=Mock())
        self.c.analyst_futures['ANALYST_1'] = Future()
        self.c.analyst_lead_inflight['ANALYST_1'] = {'lead'}
        self.c._check_analyst_timeouts()
        self.c._check_analyst_timeouts()
        self.assertEqual(self.c.empty_analyst_scans, 0)
        self.assertEqual(self.c.history.event_count(ph.ANALYST_TIMEOUT), 1)
        session.process.kill.assert_called_once()
        self.assertNotIn('ANALYST_1', self.c.analyst_lead_inflight)

    def test_only_completed_empty_scan_increments_counter(self):
        for completed, expected in [(False, 0), (True, 1)]:
            self.c._apply_message(mq.Message('ANALYST_1', mq.ADD_ISSUES,
                {'issues': [], 'review_completed': completed}))
            self.assertEqual(self.c.empty_analyst_scans, expected)

    def test_truncated_cli_output_does_not_count_as_empty(self):
        session = self.analyst()
        session.log_path = self.root / 'truncated.log'
        session.log_path.write_text(json.dumps({'type': 'assistant', 'message': {'content': []}}))
        session.process = SimpleNamespace(process=SimpleNamespace(wait=lambda: 0),
                                          stdout_reader=SimpleNamespace(join=lambda **kw: None))
        session._wait_and_collect()
        self.c._drain_queue()
        self.assertEqual(self.c.empty_analyst_scans, 0)
        self.assertFalse(self.c.analyst_lead_seen_keys)

    def test_late_message_cannot_consume_next_dispatch_page(self):
        session = self.analyst()
        session.prepare_dispatch()
        previous = session.dispatch_id
        session.prepare_dispatch()
        self.c.analyst_lead_inflight['ANALYST_1'] = {'new-page'}
        for kind, payload in [
            (mq.ADD_ISSUES, {'issues': [], 'review_completed': True}),
            (mq.ANALYST_FINISHED, {'returncode': 0, 'review_completed': True}),
        ]:
            self.c._apply_message(mq.Message('ANALYST_1', kind,
                {**payload, 'dispatch_id': previous}))
        self.assertEqual(self.c.empty_analyst_scans, 0)
        self.assertEqual(self.c.analyst_lead_inflight['ANALYST_1'], {'new-page'})
        self.assertFalse(self.c.analyst_lead_seen_keys)

    def test_reaping_completed_analyst_drains_review_confirmation_first(self):
        session = self.analyst()
        session.prepare_dispatch()
        self.c.analyst_lead_inflight['ANALYST_1'] = {'reviewed-page'}
        future = Future()
        future.set_result(None)
        self.c.analyst_futures['ANALYST_1'] = future
        self.c.queue.put(mq.Message('ANALYST_1', mq.ADD_ISSUES,
            {'issues': [], 'review_completed': True, 'dispatch_id': session.dispatch_id}))
        self.c.queue.put(mq.Message('ANALYST_1', mq.ANALYST_FINISHED,
            {'returncode': 0, 'review_completed': True, 'dispatch_id': session.dispatch_id}))
        self.c._reap_finished_futures()
        self.assertEqual(self.c.analyst_lead_seen_keys, {'reviewed-page'})
        self.assertEqual(self.c.empty_analyst_scans, 1)
        self.assertNotIn('ANALYST_1', self.c.analyst_futures)

    def test_failed_analyst_start_releases_page_without_empty_scan(self):
        self.analyst()
        self.c.analyst_lead_inflight['ANALYST_1'] = {'retry-page'}
        future = Future()
        future.set_exception(RuntimeError('failed to reset temporary worktree'))
        self.c.analyst_futures['ANALYST_1'] = future
        self.c._reap_finished_futures()
        self.assertNotIn('ANALYST_1', self.c.analyst_lead_inflight)
        self.assertEqual(self.c.empty_analyst_scans, 0)
        self.assertEqual(self.c.agent_crashes, 1)

    def test_unreviewed_page_can_dispatch_after_three_empty_scans(self):
        self.leads()
        self.c.empty_analyst_scans = 3
        self.c._check_no_actionable_stop()
        self.assertEqual(self.c.stop_reason, '')
        self.assertTrue(self.c._has_actionable_work(self.c.backlog.snapshot(), [], ['ANALYST_1']))

    def test_reviewed_candidates_allow_clean_exhaustion(self):
        leads = self.leads()
        self.c.analyst_lead_seen_keys.update(l.key for l in leads)
        self.c.empty_analyst_scans = 3
        self.assertFalse(self.c._has_actionable_work(self.c.backlog.snapshot(), [], ['ANALYST_1']))
        self.c._check_no_actionable_stop()
        self.assertEqual(self.c.stop_reason, 'no_actionable_work')

    def test_analyst_wave_is_not_refilled_mid_wave(self):
        self.leads(2)
        self.c.empty_analyst_scans = 3
        self.c.analyst_futures['ANALYST_2'] = Future()
        self.assertFalse(self.c._has_actionable_work(self.c.backlog.snapshot(), [], ['ANALYST_1']))

    def test_finished_cli_keeps_assignment_until_gate_settles(self):
        iid = self.issue()
        session = self.session(active=True)
        future = Future()
        future.set_result(None)
        self.c.programmer_futures['PROG_1'] = future
        self.finished()
        self.c._reap_finished_futures()
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, IN_PROGRESS)
        self.assertIn('PROG_1', self.c.programmer_futures)
        self.gate()
        session.gate_active.return_value = False
        self.c._reap_finished_futures()
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, DONE)
        self.assertNotIn('PROG_1', self.c.programmer_futures)
        self.assertEqual(self.c.state.merges, 1)

    def test_failed_detached_gate_returns_issue_for_retry(self):
        iid = self.issue()
        session = self.session(active=True)
        future = Future()
        future.set_result(None)
        self.c.programmer_futures['PROG_1'] = future
        self.finished()
        session.gate_active.return_value = False
        self.c._reap_finished_futures()
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, TODO)

    def test_skip_waits_for_gate_and_success_wins(self):
        iid = self.issue()
        session = self.session(active=True)
        self.c._apply_message(mq.Message('PROG_1', mq.MARK_SKIPPED,
                                        {'issue_id': iid, 'reason': 'already fixed'}))
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, IN_PROGRESS)
        self.gate()
        session.gate_active.return_value = False
        self.c._release_programmer_assignments('PROG_1')
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, DONE)

    def test_deferred_skip_is_kept_if_gate_did_not_merge(self):
        iid = self.issue()
        session = self.session(active=True)
        self.c._apply_message(mq.Message('PROG_1', mq.MARK_SKIPPED,
                                        {'issue_id': iid, 'reason': 'infeasible'}))
        session.gate_active.return_value = False
        self.c._release_programmer_assignments('PROG_1')
        item = self.c.backlog.snapshot().items[iid]
        self.assertEqual(item.status, SKIPPED)
        self.assertEqual(item.skip_reason, 'infeasible')

    def test_old_owner_cannot_skip_a_reassigned_issue(self):
        iid = self.issue(owner='PROG_2')
        self.c._apply_message(mq.Message('PROG_1', mq.MARK_SKIPPED,
                                        {'issue_id': iid, 'reason': 'late skip'}))
        item = self.c.backlog.snapshot().items[iid]
        self.assertEqual(item.status, IN_PROGRESS)
        self.assertEqual(item.assigned_to, 'PROG_2')

    def test_success_is_recovered_without_current_owner_or_future(self):
        iid = self.issue(status=TODO)
        self.gate()
        self.assertEqual(self.c._recover_active_gate_merges(), 1)
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, DONE)
        self.assertEqual(self.c.state.merges, 1)

    def test_merge_notifications_are_idempotent_and_done_is_terminal(self):
        iid = self.issue()
        session = self.session()
        self.gate()
        message = mq.Message('PROG_1', mq.MERGE_RESULT,
                             {'issue_id': iid, 'penalty_before': 100.0, 'penalty_after': 80.0})
        self.c._apply_message(message)
        self.c._apply_message(message)
        self.c._recover_active_gate_merges()
        self.c._apply_message(mq.Message('PROG_1', mq.MARK_SKIPPED,
                                        {'issue_id': iid, 'reason': 'late skip'}))
        self.c.backlog.return_to_todo(iid)
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, DONE)
        self.assertEqual(self.c.state.merges, 1)
        self.c._measure.assert_called_once()
        session.reset_timeout_clock.assert_called_once()

    def test_two_distinct_commits_for_same_issue_are_counted_once_each(self):
        self.issue()
        self.gate(commit='first')
        self.gate(commit='second', before=80, after=75)
        self.assertEqual(self.c._recover_active_gate_merges(), 2)
        self.assertEqual(self.c._recover_active_gate_merges(), 0)
        self.assertEqual(self.c.state.merges, 2)
        self.assertEqual(self.c.stagnation.counter, 1)

    def test_resume_ledger_recognizes_legacy_events_and_recovers_missing_success(self):
        self.issue()
        self.issue('ISSUE-0002', line=2)
        self.gate()
        self.gate('ISSUE-0002', commit='second', before=80, after=60)
        self.c.history.record(ph.MERGE, penalty=80, agent='PROG_1', issue_id='ISSUE-0001',
            gate_penalty_before=100, gate_penalty_after=80, gate_reduction=20)
        self.assertEqual(self.c._recover_active_gate_merges(), 1)
        self.assertEqual(self.c.state.merges, 2)
        self.assertEqual(self.c.backlog.snapshot().items['ISSUE-0001'].status, DONE)
        self.c.history = PenaltyHistory.load(self.c.history.path)
        self.c.state = RunState.load(self.cfg.state_path)
        self.assertEqual(self.c._recover_active_gate_merges(), 0)
        self.assertEqual(self.c.state.merges, 2)

    def test_late_historical_merge_does_not_erase_newer_timeout(self):
        self.issue(status=TODO)
        self.c.history.started_at = 1000
        self.c.history.events = [dict(event=ph.TIMEOUT_KILL, elapsed_sec=30, penalty=80)]
        self.gate(timestamp=1020)
        self.c._recover_active_gate_merges()
        self.assertEqual(self.c.stagnation.counter, 1)

    def test_stagnation_uses_gate_values_instead_of_rounded_model_report(self):
        iid = self.issue()
        self.gate(after=90)
        self.c._apply_message(mq.Message('PROG_1', mq.MERGE_RESULT,
            {'issue_id': iid, 'penalty_before': 100, 'penalty_after': 89.99}))
        self.assertEqual(self.c.stagnation.counter, 1)

    def test_forged_report_without_gate_evidence_is_ignored(self):
        iid = self.issue()
        self.c._apply_message(mq.Message('PROG_2', mq.MERGE_RESULT,
            {'issue_id': iid, 'penalty_before': 100, 'penalty_after': 80}))
        self.assertEqual(self.c.backlog.snapshot().items[iid].status, IN_PROGRESS)
        self.assertEqual(self.c.state.merges, 0)

    def test_exhaustion_and_budget_wait_for_detached_gate(self):
        self.session(active=True)
        self.c.empty_analyst_scans = 3
        self.c._check_no_actionable_stop()
        self.assertEqual(self.c.stop_reason, '')
        self.c.budget_dispatch_closed = True
        self.c.budget_trigger = 'cost_cny'
        self.c._token_snapshot = Mock(return_value={'totals': {}})
        self.assertTrue(self.c._check_token_budget())
        self.assertEqual(self.c.stop_reason, '')


if __name__ == '__main__':
    unittest.main()

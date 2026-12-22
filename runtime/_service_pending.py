"""Pending proposal decisions and approval workers for AgentRuntime.

Worker creation and execution resolve the service module's bindings lazily:
existing callers can still replace those dependencies at their original paths.
"""
from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from editing.model import EditStatus, PendingEdit
from runtime.persistence import PersistenceError
from runtime.privileged_turn import PendingPrivilege
from runtime.runtime_guard import RuntimeWriteError

if TYPE_CHECKING:
    from runtime.service import AgentRuntime


def pending(self: AgentRuntime) -> dict[int | str, PendingEdit | PendingPrivilege]:
    with self._condition:
        entries: dict[int | str, PendingEdit | PendingPrivilege] = {
            identity: deepcopy(edit)
            for identity, edit in self.state.edit_store.pending().items()
        }
        entries.update(self.state.privileged_turn.pending())
        return entries


def decide_pending(
    self: AgentRuntime, identity: int | str, *, accept: bool, client_id: str | None = None,
) -> str:
    with self._condition:
        self._require_open()
        if isinstance(identity, str):
            self._require_approver(client_id)
            decision = self.state.privileged_turn.decide(identity, accept=accept)
            suffix = ("Acceptance is not execution; Windows UAC follows if still eligible."
                      if accept else "No execution.")
            message = f"Administrator request #{identity}: {decision}. {suffix}"
            self._message("Approval", message)
        else:
            edit = self.state.edit_store.get(identity)
            if accept and edit is not None and edit.kind in ('git_commit', 'git_push'):
                return self._start_git_approval(identity)
            if accept and edit is not None and edit.kind == 'sandbox_job':
                return self._start_sandbox_job_approval(identity)
            if accept and edit is not None and edit.kind == 'sandbox_apply':
                return self._start_sandbox_apply_approval(identity)
            # Shared by all runtimes on a multi-chat host. Revalidation and
            # application must not race another chat's filesystem approval.
            with self._file_decision_lock:
                if accept:
                    try:
                        message = self.state.edit_store.approve(
                            identity, installation_root=self.state.installation_root,
                        )
                    except RuntimeWriteError as exc:
                        # The store has durably rejected this proposal. Make the
                        # removal visible to other clients even though F9 failed.
                        self._message("Approval", f"Proposal #{identity} rejected: {exc}")
                        self._publish("state_changed")
                        raise
                else:
                    message = self.state.edit_store.reject(identity)
            self._message("System", message)
            if accept:
                cwd_message = self._ensure_existing_cwd()
                if cwd_message:
                    self._message("System", cwd_message)
        self._publish("state_changed")
        return message


def _start_git_approval(self: AgentRuntime, identity: int) -> str:
    from runtime import service

    # Called under _condition; claim the proposal durably before returning
    # to the UI. A long push never holds the runtime condition or API ledger.
    if self._git_worker is not None and self._git_worker.is_alive():
        raise service.RuntimeBusyError('Another approved Git request is still running')
    edit = self.state.edit_store.begin_git_approval(identity)
    worker = service.Thread(target=self._execute_git_approval, args=(edit,), name='agent-git-approval', daemon=True)
    self._git_worker = worker
    action = 'pushing to the remote' if edit.kind == 'git_push' else 'creating a local commit (no push)'
    message = f'Git request #{identity} accepted. Rechecking the review before {action}.'
    self._message('Approval', message)
    self._publish('state_changed')
    try:
        worker.start()
    except RuntimeError:
        self.state.edit_store.finish_git_approval(edit.id, 'rejected')
        message = f'Git request #{identity} did not run: approval worker could not start.'
        self._message('Approval', message)
        self._publish('state_changed')
    return message


def _execute_git_approval(self: AgentRuntime, edit: PendingEdit) -> None:
    from runtime import service

    try:
        if edit.kind == 'git_push':
            assert edit.git_push is not None
            with self._file_decision_lock:
                status, result = service.apply_push(
                    edit.path, edit.git_push, installation_root=self.state.installation_root,
                )
        else:
            assert edit.git_commit is not None
            # Git always requires human approval. In an auto-apply session also
            # review the accepted diff, without holding either runtime lock.
            safety = self.head_safety
            review = None
            if safety.auto_apply_mode != 'off':
                review = safety.review_commit_diff(str(edit.path), edit.git_commit.files, edit.diff)
            if review and review['verdict'] == 'halt' and safety.config.watcher.mode == 'enforce':
                status, result = 'rejected', f"Safety watcher halted commit: {review['summary']}"
            else:
                with self._file_decision_lock:
                    status, result = service.apply_commit(
                        edit.path, edit.git_commit, installation_root=self.state.installation_root,
                    )
    except Exception:  # noqa: BLE001
        status = 'outcome_unknown'
        target = 'the remote branch' if edit.kind == 'git_push' else 'the local branch'
        result = f'Git outcome unknown. Inspect {target} before retrying.'
    with self._condition:
        try:
            self.state.edit_store.finish_git_approval(edit.id, status)
            self._message('Approval', f'Git request #{edit.id}: {result}')
            self._publish('state_changed')
        except PersistenceError as error:
            self._persistence_error = str(error)
            self._closed = True
            self.state.privileged_turn.revoke()
            self._messages.append(('Error', f'Git request #{edit.id}: {result} Could not save the outcome.'))
        finally:
            self._condition.notify_all()


def _approval_in_progress(self: AgentRuntime) -> bool:
    workers = (self._git_worker, self._sandbox_worker, self._sandbox_apply_worker)
    return any(worker is not None and worker.is_alive() for worker in workers)


def _start_sandbox_job_approval(self: AgentRuntime, identity: int) -> str:
    from runtime import service

    # Persist the one-shot claim before asynchronous revalidation and queue writes.
    if self._sandbox_worker is not None and self._sandbox_worker.is_alive():
        raise service.RuntimeBusyError('Another approved sandbox job is still being queued')
    edit = self.state.edit_store.begin_sandbox_job(identity)
    worker = service.Thread(target=self._execute_sandbox_job_approval, args=(edit,), name='agent-sandbox-approval', daemon=True)
    self._sandbox_worker = worker
    message = f'Sandbox job #{identity} accepted. Rechecking the approved workspace before queueing.'
    self._message('Approval', message)
    self._publish('state_changed')
    try:
        worker.start()
    except RuntimeError:
        self.state.edit_store.finish_sandbox_job(edit.id, 'rejected')
        message = f'Sandbox job #{identity} was not queued: approval worker could not start.'
        self._message('Approval', message)
        self._publish('state_changed')
    return message


def _execute_sandbox_job_approval(self: AgentRuntime, edit: PendingEdit) -> None:
    from runtime import service

    status: EditStatus
    plan = edit.sandbox_job
    assert plan is not None
    try:
        status, result = service.apply_sandbox_job(plan)
    except Exception:  # noqa: BLE001
        status = 'outcome_unknown'
        result = f'Queue outcome unknown for {plan.job_id}. Inspect sandbox_status before taking further action.'
    with self._condition:
        try:
            self.state.edit_store.finish_sandbox_job(edit.id, status)
            self._message('Approval', f'Sandbox job #{edit.id}: {result}')
            self._publish('state_changed')
        except PersistenceError as error:
            self._persistence_error = str(error)
            self._closed = True
            self.state.privileged_turn.revoke()
            self._messages.append(('Error', f'Sandbox job #{edit.id}: {result} Could not save the outcome.'))
        finally:
            self._condition.notify_all()


def _start_sandbox_apply_approval(self: AgentRuntime, identity: int) -> str:
    from runtime import service

    # Persist the one-shot claim before asynchronous revalidation and working tree changes.
    if self._sandbox_apply_worker is not None and self._sandbox_apply_worker.is_alive():
        raise service.RuntimeBusyError('Another approved Sandbox apply is still running')
    edit = self.state.edit_store.begin_sandbox_apply(identity)
    worker = service.Thread(target=self._execute_sandbox_apply_approval, args=(edit,),
                    name='agent-sandbox-apply', daemon=True)
    self._sandbox_apply_worker = worker
    message = f'Sandbox apply #{identity} accepted. Rechecking the approved workspace before updating the working tree.'
    self._message('Approval', message)
    self._publish('state_changed')
    try:
        worker.start()
    except RuntimeError:
        self.state.edit_store.finish_sandbox_apply(edit.id, 'rejected')
        message = f'Sandbox apply #{identity} did not run: approval worker could not start.'
        self._message('Approval', message)
        self._publish('state_changed')
    return message


def _execute_sandbox_apply_approval(self: AgentRuntime, edit: PendingEdit) -> None:
    from runtime import service

    status: EditStatus
    plan = edit.sandbox_apply
    assert plan is not None
    try:
        with self._file_decision_lock:
            status, result = service.apply_sandbox_apply(
                plan, installation_root=self.state.installation_root,
            )
    except Exception:  # noqa: BLE001 - the durable one-shot claim must be finalized.
        status = 'outcome_unknown'
        result = f'Apply outcome unknown for {plan.job_id}. Inspect the working tree before retrying.'
    with self._condition:
        try:
            self.state.edit_store.finish_sandbox_apply(edit.id, status)
            self._message('Approval', f'Sandbox apply #{edit.id}: {result}')
            self._publish('state_changed')
        except PersistenceError as error:
            self._persistence_error = str(error)
            self._closed = True
            self.state.privileged_turn.revoke()
            self._messages.append(('Error', f'Sandbox apply #{edit.id}: {result} Could not save the outcome.'))
        finally:
            self._condition.notify_all()


def decide_file_pending(self: AgentRuntime, identity: int, *, accept: bool, revision: str) -> str:
    from runtime.wire import proposal_revision
    with self._condition:
        edit = self.state.edit_store.pending().get(identity)
        if edit is None:
            raise ValueError("Proposal is no longer pending")
        if proposal_revision(edit, self.state.chat_session_id) != revision:
            raise ValueError("Proposal changed; review it again before deciding")
        return self.decide_pending(identity, accept=accept)


def _require_approver(self: AgentRuntime, identity: str | None) -> None:
    if identity is None or not self._clients.get(identity, False):
        raise PermissionError("A connected approval-capable client is required")

"""Explicit execution policies for client jobs and scheduled workflows."""

from functools import partial

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.remote import JOB_POLICIES, RemoteApi
from cdw.application.interactive import InteractiveTasks
from cdw.domain.schedules import WorkflowRunState


class ClientOperations:
    def __init__(self, service, tasks, queue, reservations):
        self.service = service
        self.tasks = tasks
        self.queue = queue
        self.reservations = reservations
        self.inputs = InteractiveTasks(service, tasks, reservations)
        self._handlers = {name: self._bind(name, policy) for name, policy in JOB_POLICIES.items()}

    def _bind(self, name, policy):
        if policy.handler == "collection":
            return lambda cancel, progress, args, kwargs: self.inputs.collect(args[0], cancel, progress, **kwargs)
        if policy.handler == "source_task":
            return lambda cancel, progress, args, kwargs: self.inputs.run_source_task(*args, cancel=cancel, progress=progress, **kwargs)
        if policy.handler == "result_task":
            return lambda cancel, progress, args, kwargs: self.inputs.run_result_task(args[1], args[0], args[2], cancel)
        target = self.tasks if policy.handler == "task" else self.service
        wrap = self._cancellable if policy.cancellable else self._plain
        return wrap(getattr(target, name))

    @staticmethod
    def _plain(method):
        return lambda cancel, progress, args, kwargs: method(*args, **kwargs)

    @staticmethod
    def _cancellable(method):
        return lambda cancel, progress, args, kwargs: method(*args, cancel=cancel, **kwargs)

    def submit(self, operation, arguments, keywords, session):
        if operation not in self._handlers:
            raise CdwError(ErrorCode.NOT_FOUND, operation)
        key = None
        if operation in RemoteApi.RESULT_OPERATIONS:
            key = arguments[0] if arguments else keywords["snapshot_id"]
            if not isinstance(key, str):
                raise CdwError(ErrorCode.NOT_FOUND)

        def work(cancel, progress):
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            if operation == "preview_plan":
                return self.tasks.preview_plan(*arguments, session=session, cancel=cancel)
            if operation == "run_task":
                return self.tasks.run_task(*arguments, cancel=cancel, progress=progress, **keywords)
            return self._handlers[operation](cancel, progress, arguments, keywords)

        return self.queue.submit(operation, work, session, input_id=key)


class WorkflowRunner:
    def __init__(self, tasks, schedules, queue, reservations):
        self.tasks = tasks
        self.schedules = schedules
        self.queue = queue
        self.reservations = reservations

    def launch(self, request):
        workflow = self.schedules.get_workflow(request.workflow_id)
        task = self.tasks.get_task(workflow.task_id)
        keys = (("workflow", workflow.id), ("task", task.id))
        if not self.reservations.acquire(*keys):
            self.schedules.skipped_overlap(request)
            return
        try:
            work = partial(self._execute, request, task, keys)
            self.queue.submit("workflow", work, "scheduler", identifier=request.id)
        except Exception:
            self.reservations.release(*keys)
            raise

    def _execute(self, request, task, keys, cancel, progress):
        run = None
        try:
            self.schedules.start_run(request)
            with self.tasks.history.record(task.id, scheduled=True) as run:
                if task.plan:
                    outcome = self.tasks.run_plan(task, cancel, progress, request.id, run=run)
                else:
                    run.stage = "program"
                    outcome = self.tasks.run_definition(task, None, cancel)
            self.schedules.finish_run(request.id, WorkflowRunState.SUCCEEDED,
                                      stdout=outcome.stdout, stderr=outcome.stderr)
            return request.id
        except Exception as error:
            if isinstance(error, CdwError) and error.code is ErrorCode.CANCELLED:
                state = WorkflowRunState.CANCELLED
            elif task.plan and task.plan.destination:
                state = WorkflowRunState.FILE_FAILED
            else:
                state = WorkflowRunState.TASK_FAILED
            if run is not None and run.stage == "source":
                # A preset can echo its bound arguments in a diagnostic.
                details = str(error) if isinstance(error, CdwError) else str(CdwError(ErrorCode.INTERNAL))
            else:
                details = f"{error}\n{error.details}".strip() if isinstance(error, CdwError) else str(error)
            self.schedules.finish_run(request.id, state, details=details)
            raise
        finally:
            self.reservations.release(*keys)

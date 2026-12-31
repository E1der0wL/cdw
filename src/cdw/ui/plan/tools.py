"""Prepare SQL tool inputs and register structured steps in the task editor."""
from cdw.domain.contracts import CdwError
from cdw.domain.plans import TaskPlan
from cdw.ui.sql_tools.dialog import StepDialog


class PlanTools:
    def __init__(self, editor):
        self.editor = editor

    def configure(self, kind, index=None):
        editor = self.editor
        editor.inspect_timer.stop()
        if not editor.sources or editor.worker:
            return
        draft = editor.draft.draft_steps() if index is None else []
        stop = editor.draft.editing.index if editor.draft.editing else index
        inputs = [*editor.steps[:stop], *draft]
        active = [step["name"] for step in inputs if step.get("enabled", True)]
        refs = [s.alias for s in editor.sources] + active
        base = active[-1] if active else refs[0]
        # A reopened plan may deliberately have unloaded sources. A tool only
        # needs its own input. Also offer any sources already inspected by the user.
        needed = [base]
        if index is not None:
            step = editor.steps[index]
            needed = [step[key] for key in ("input", "right") if step.get(key) in refs] or [base]

        def show():
            schemas = {key: editor.schemas[key] for key in refs if key in editor.schemas}
            self._open(kind, index, schemas, base, draft)

        if editor.previews.has_schemas(needed, inputs if draft else None):
            show()
        else:
            editor.run_preview(steps=tuple(inputs), schema_only=True, final_only=index is None, then=show)

    def _open(self, kind, index, schemas, base, draft):
        editor = self.editor
        if index is None:
            right = None
            if not draft and editor.previews.preferred_source in schemas:
                base, right = editor.previews.preferred_source, base
            register = None if draft or editor.has_unapplied_changes else self._register_helper
            reserved = [s.alias for s in editor.sources] + [s["name"] for s in editor.steps]
            step = editor.sql_panel.prepare(kind, schemas, base, right=right, reserved=reserved, on_register=register)
            if step is not None:
                self.insert_sql([*draft, step])
                editor.sql_panel.focus_editor()
            return
        dialog = StepDialog(kind, schemas, editor.steps[index], editor, environments=editor.sql_panel.environments)
        try:
            if dialog.exec():
                steps = editor._renamed(editor.steps, editor.steps[index]["name"], dialog.step["name"], index + 1)
                steps[index] = dialog.step if editor.steps[index].get("enabled", True) else dict(dialog.step, enabled=False)
                editor._validate_steps(steps, index)
        except ValueError as exc:
            editor._set_status(str(exc))
        finally:
            dialog.deleteLater()

    def _register_helper(self, step):
        editor = self.editor
        editor._validate_steps([*editor.steps, step], len(editor.steps), applying=True)

    def insert_sql(self, draft):
        editor = self.editor

        def render(steps):
            prefix = editor.steps[:editor.draft.editing.index] if editor.draft.editing else editor.steps
            TaskPlan(tuple(editor.sources), (*prefix, *steps))
            return editor.service.plan_sql(editor.sources, steps)

        try:
            reserved = [s.alias for s in editor.sources] + [s["name"] for s in editor.steps]
            editor.sql_panel.insert(draft, reserved, render)
        except (CdwError, ValueError, KeyError) as exc:
            editor._set_status(str(exc))

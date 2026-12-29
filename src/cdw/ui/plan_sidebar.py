"""Source and step lists for a task plan."""
from cdw.i18n import tr
from cdw.ui.panels import Panel, PanelGroup, PanelList


class _PlanPane(Panel):
    def __init__(self, title, labels, *, theme):
        super().__init__(title, theme=theme)
        self.table = PanelList(labels, theme=theme)
        self.content.addWidget(self.table, 1)


class PlanSidebar(PanelGroup):
    def __init__(self, *, theme):
        sources = _PlanPane(tr("plan.sources"), (tr("plan.alias"), tr("dbfile.source")), theme=theme)
        steps = _PlanPane(tr("plan.steps"), (tr("plan.apply"), tr("plan.one_step"), tr("common.name")),
                          theme=theme)
        super().__init__((sources, steps), (200, 300), theme=theme)
        self.sources, self.steps = sources, steps

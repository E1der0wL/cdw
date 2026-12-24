from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.pages.base import BasePage, PageId, PageSpec


class PivotPage(BasePage):
    SPEC = PageSpec(PageId.PIVOT, tr("pages.pivot.title"), tr("pages.pivot.title"), "", IconName.TABLE)

    def __init__(self, parent=None, *, theme=None):
        super().__init__(parent, theme=theme)
        self.build_content()

    def build_content(self):
        """Reserved for pivot tables and charts."""

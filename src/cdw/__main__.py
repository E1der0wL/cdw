from __future__ import annotations

from cdw.i18n import tr

import argparse
import gc
import os
import sys
from pathlib import Path

from cdw import __version__
from cdw.branding import APP_FULL_NAME, APP_NAME
from cdw.config import AppConfig, QT_BINDING, build_config
from cdw.domain.contracts import CdwError, ErrorCode

ORGANIZATION_NAME = APP_NAME
STARTUP_ERROR_TITLE = tr('startup.startup_error_title').format(app_name=APP_NAME)
GUI_DESCRIPTION = APP_FULL_NAME


def _open_desktop(config: AppConfig):
    from cdw.desktop import DesktopService
    from cdw.ui.widgets import CdwMessageBox

    try:
        return DesktopService(config)
    except CdwError as exc:
        if exc.code != ErrorCode.METADATA_FORMAT:
            raise
        directory = config.data_directory
        alternative = build_config(directory.parent / f"{directory.name}-v{config.METADATA_SCHEMA_VERSION}")
        if alternative.data_directory == directory:
            raise
        exists = alternative.metadata_database.exists()
        action = CdwMessageBox.Action.OPEN_FOLDER if exists else CdwMessageBox.Action.CREATE_FOLDER
        prompt = tr("startup.open_folder") if exists else tr("startup.new_folder")
        text = f"{exc}\n{exc.details}\n\n{prompt.format(path=alternative.data_directory)}"
        if CdwMessageBox.question(None, action, text) != CdwMessageBox.Yes:
            return None
    return DesktopService(alternative)


def run_gui(data_directory: Path | None = None) -> int:
    # GUI imports can modify PATH and add library-specific environment variables.
    launch_environment = dict(os.environ)
    os.environ["QT_API"] = QT_BINDING
    from qtpy.QtWidgets import QApplication
    from cdw.ui.command_editor import EnvironmentEditor
    from cdw.ui.main_window import MainWindow
    from cdw.ui.widgets import CdwMessageBox

    application = QApplication.instance() or QApplication(sys.argv[:1])
    EnvironmentEditor.set_launch_environment(application, launch_environment)
    application.setApplicationName(APP_NAME)
    application.setApplicationVersion(__version__)
    application.setOrganizationName(ORGANIZATION_NAME)
    config = build_config(data_directory)
    try:
        service = _open_desktop(config)
        if service is None:
            return 1
        try:
            service.environments.launch = launch_environment
            window = MainWindow(service)
            window.show()
            exit_code = application.exec()
        finally:
            service.close()
        # Release cycles containing Qt widgets and pixmaps while Qt is still alive.
        del window
        gc.collect()
        return exit_code
    except (CdwError, OSError) as exc:
        details = exc.details if isinstance(exc, CdwError) else ""
        CdwMessageBox.warning(None, STARTUP_ERROR_TITLE, f"{exc}\n{details}".strip())
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=GUI_DESCRIPTION)
    parser.add_argument("--data-dir", type=Path, help=tr('startup.main'))
    parser.add_argument("--version", action="version", version=__version__)
    arguments = parser.parse_args(argv)
    return run_gui(arguments.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hyphy_engine.paths import PACKAGE_ROOT, analysis_reports, data_root


class PathsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_default_data_is_outside_the_package(self):
        with patch.dict('os.environ', {}, clear=True), patch.object(Path, 'home', return_value=self.root):
            self.assertEqual(data_root(), self.root / '.local/share/hyphy-engine')
            self.assertFalse(data_root().is_relative_to(PACKAGE_ROOT))
            self.assertEqual(analysis_reports(), data_root() / '.runtime/audio-analysis')

    def test_legacy_settings_and_existing_workspace(self):
        base = self.root / 'data'
        legacy, current = base / 'afterhours', base / 'hyphy-engine'
        legacy.mkdir(parents=True)
        with patch.dict('os.environ', {'XDG_DATA_HOME': str(base)}, clear=True):
            self.assertEqual(data_root(), legacy)
            current.mkdir()
            self.assertEqual(data_root(), current)
            with patch.dict('os.environ', {'AFTERHOURS_DATA_ROOT': str(legacy)}):
                self.assertEqual(data_root(), legacy)
                with patch.dict('os.environ', {'HYPHY_ENGINE_DATA_ROOT': str(current)}):
                    self.assertEqual(data_root(), current)

    def test_data_and_analysis_overrides(self):
        xdg = self.root / 'xdg'
        with patch.dict('os.environ', {'XDG_DATA_HOME': str(xdg)}, clear=True):
            self.assertEqual(data_root(), xdg / 'hyphy-engine')
            with patch.dict('os.environ', {'HYPHY_ENGINE_DATA_ROOT': str(self.root / 'legacy')}):
                self.assertEqual(analysis_reports(), self.root / 'legacy/.runtime/audio-analysis')
                with patch.dict('os.environ', {'HYPHY_ENGINE_ANALYSIS_REPORTS_DIR': str(self.root / 'reports')}):
                    self.assertEqual(analysis_reports(), self.root / 'reports')

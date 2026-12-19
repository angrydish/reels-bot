import subprocess
import unittest
from unittest.mock import patch

from tools.manual_release import IMAGE, ReleaseError, push, registry

TAG = IMAGE + ':v1.2.1'
PIN = IMAGE + '@sha256:' + 'a' * 64


class PublicationTests(unittest.TestCase):
    def test_only_explicit_missing_tag_permits_a_new_push(self):
        result = subprocess.CompletedProcess([], 1, '', f'ERROR: {TAG}: not found\n')
        with patch('tools.manual_release.subprocess.run', return_value=result):
            self.assertIsNone(registry(TAG))
            for error in ('unauthorized', 'timeout', 'not found', 'ERROR: another/image: not found'):
                result.stderr = error
                with self.assertRaises(ReleaseError):
                    registry(TAG)

    @patch('tools.manual_release.run')
    @patch('tools.manual_release.registry', return_value=PIN)
    def test_retry_reuses_existing_version_and_concurrent_push_is_rejected(self, remote, run):
        self.assertEqual(push(TAG, 'id', PIN), PIN)
        with self.assertRaisesRegex(ReleaseError, 'changed'):
            push(TAG, 'id', None)
        run.assert_not_called()

    @patch('tools.manual_release.subprocess.check_output', return_value='[]')
    @patch('tools.manual_release.run')
    @patch('tools.manual_release.registry', side_effect=[None, PIN])
    def test_remote_digest_must_belong_to_tested_image(self, remote, run, inspect):
        with self.assertRaisesRegex(ReleaseError, 'tested image'):
            push(TAG, 'id', None)

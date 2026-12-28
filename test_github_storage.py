import unittest
from unittest.mock import patch
import github_storage

class StorageTest(unittest.TestCase):
    def test_bounded_summary_and_units(self):
        def api(path):
            if 'actions/artifacts' in path:
                return {'total_count': 2, 'artifacts': [{'id': 1, 'name': 'build', 'size_in_bytes': 100}]}
            return {'full_name': 'owner/game', 'size': 42}
        with patch.object(github_storage, '_api', side_effect=api):
            result = github_storage.report('owner/game', 1)
        self.assertEqual(result['repositorySizeKiB'], 42)
        self.assertEqual(result['returnedArtifactBytes'], 100)
        self.assertTrue(result['artifactsTruncated'])

    def test_rejects_invalid_inputs_before_calling_github(self):
        with patch.object(github_storage, '_api') as api:
            for name, limit in [('https://bad/repo', 1), ('a/b/../../x', 1), ('a/b', 0), ('a/b', True)]:
                with self.assertRaises(ValueError): github_storage.report(name, limit)
            api.assert_not_called()

if __name__ == '__main__': unittest.main()

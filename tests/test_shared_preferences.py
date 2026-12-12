from pathlib import Path
import os
import subprocess
import tempfile
import unittest

from assistant_mesh.shared_preferences import DOCUMENT, git, sync


class SharedPreferencesTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.laptop, self.tokyo = [Path(private.name) / node for node in ('laptop', 'tokyo')]
        self.laptop.mkdir(mode=0o700)
        git(self.laptop, 'init', '-b', 'shared')
        self.configure(self.laptop)
        (self.laptop / DOCUMENT).write_text('Alpha\nMiddle\nOmega\n')
        git(self.laptop, 'add', '--', DOCUMENT)
        git(self.laptop, 'commit', '-m', 'Import reviewed preferences')
        subprocess.run(['git', 'clone', '--quiet', '--no-local', str(self.laptop), str(self.tokyo)], check=True)
        os.chmod(self.tokyo, 0o700)
        self.configure(self.tokyo)
        git(self.laptop, 'remote', 'add', 'tokyo', str(self.tokyo))

    def configure(self, root):
        git(root, 'config', 'amita.memoryNode', root.name)
        git(root, 'config', 'user.name', root.name)
        git(root, 'config', 'user.email', root.name + '@amita.invalid')

    def test_disconnect_merge_conflict_and_revocation(self):
        local = self.laptop / DOCUMENT
        remote = self.tokyo / DOCUMENT
        (self.laptop / 'local-only').write_text('private')
        local.write_text('Local alpha\nMiddle\nOmega\n')
        remote.write_text('Alpha\nMiddle\nRemote omega\n')
        sync(self.tokyo)
        merged = sync(self.laptop, 'tokyo')
        self.assertEqual('ready', merged['status'])
        self.assertEqual(merged['revision'], sync(self.tokyo)['revision'])
        self.assertEqual('Local alpha\nMiddle\nRemote omega\n', remote.read_text())
        self.assertFalse((self.tokyo / 'local-only').exists())

        local.write_text('One selection\n')
        remote.write_text('Another selection\n')
        sync(self.tokyo)
        self.assertEqual('needs_merge', sync(self.laptop, 'tokyo')['status'])
        self.assertEqual('needs_merge', sync(self.tokyo)['status'])
        self.assertEqual('One selection\n', local.read_text())
        self.assertEqual('Another selection\n', remote.read_text())

    def test_deleted_item_and_rejected_link(self):
        (self.tokyo / DOCUMENT).unlink()
        sync(self.tokyo)
        sync(self.laptop, 'tokyo')
        self.assertFalse((self.laptop / DOCUMENT).exists())
        (self.laptop / DOCUMENT).symlink_to('/etc/passwd')
        with self.assertRaisesRegex(ValueError, 'invalid_document'):
            sync(self.laptop, 'tokyo')

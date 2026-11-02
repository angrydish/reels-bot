import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.deploy import Deployer, DeploymentError, IMAGE_REPOSITORY, IMAGE_SOURCE


def image_id(char):
    return 'sha256:' + char * 64


def reference(char):
    return IMAGE_REPOSITORY + '@' + image_id(char)


class Inventory:
    def __init__(self):
        self.images = {}
        self.rows = []
        self.used = []
        self.calls = []
        self.removed = []
        self.fail_remove = False
        self.fail_inspect = False
        self.invalid_container = False
        for char in ('a', 'b', 'c'):
            self.add(char)

    def add(self, char, repository=IMAGE_REPOSITORY):
        ref = repository + '@' + image_id(char)
        self.rows.append({'Repository': repository, 'Digest': image_id(char), 'ID': image_id(char)})
        self.images[image_id(char)] = {'Id': image_id(char), 'RepoTags': [ref], 'RepoDigests': [ref],
            'Config': {'Labels': {'org.opencontainers.image.source': IMAGE_SOURCE}}}

    def __call__(self, command, **kwargs):
        args = command[1:]
        self.calls.append(args)
        result = ''
        if args[:2] == ['image', 'inspect']:
            value = args[-1]
            identifier = value.split('@')[-1]
            if self.fail_inspect:
                raise subprocess.CalledProcessError(1, command, stderr='do-not-print-private-details')
            metadata = self.images[identifier]
            result = metadata['Id'] if '{{.Id}}' in args else json.dumps([metadata])
        elif args[0] == 'ps':
            self_test = '--all' in args and '--no-trunc' in args
            if not self_test:
                raise AssertionError('Must protect stopped containers, too')
            result = 'unexpected' if self.invalid_container else '\n'.join(str(index + 1) * 64 for index in range(len(self.used)))
        elif args[0] == 'inspect':
            result = '\n'.join(self.used)
        elif args[:2] == ['image', 'ls']:
            if args[-1] != IMAGE_REPOSITORY:
                raise AssertionError('Inventory must be scoped to the bot repository')
            result = '\n'.join(json.dumps(row) for row in self.rows)
        elif args[:2] == ['image', 'rm']:
            if '--force' in args or '-f' in args or '--no-prune' not in args:
                raise AssertionError('Image removal must not force deletion or delete untagged parent images')
            if self.fail_remove:
                raise subprocess.CalledProcessError(1, command, stderr='image is in use')
            self.removed.append(args[-1])
        else:
            raise AssertionError('Unexpected Docker operation: ' + repr(args))
        return SimpleNamespace(stdout=result)


class ImageRetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        production = patch('deploy.deploy.ROOT', self.root)
        production.start()
        self.addCleanup(production.stop)
        logger = patch('deploy.deploy.log')
        self.log = logger.start()
        self.addCleanup(logger.stop)
        self.inventory = Inventory()
        self.deployer = Deployer(self.root, run=self.inventory)

    def cleanup(self):
        return self.deployer.cleanup_images(reference('a'), image_id('b'))

    def test_keeps_current_and_previous_removes_only_old_digest(self):
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.inventory.removed, [reference('c')])

    def test_docker_29_digest_repeated_in_repotags_is_not_a_manual_tag(self):
        self.assertEqual(self.inventory.images[image_id('c')]['RepoTags'], [reference('c')])
        self.assertEqual(self.cleanup(), 1)

    def test_classic_docker_without_repotags_is_supported(self):
        self.inventory.images[image_id('c')]['RepoTags'] = []
        self.assertEqual(self.cleanup(), 1)

    def test_stopped_or_foreign_containers_protect_their_images(self):
        self.inventory.used = [image_id('c')]
        self.assertEqual(self.cleanup(), 0)
        self.assertEqual(self.inventory.removed, [])

    def test_foreign_repository_is_never_deleted_even_with_our_source_label(self):
        self.inventory.add('d', 'valkey/valkey')
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.inventory.removed, [reference('c')])

    def test_wrong_source_label_is_not_owned(self):
        self.inventory.images[image_id('c')]['Config']['Labels']['org.opencontainers.image.source'] = 'another-project'
        self.assertEqual(self.cleanup(), 0)

    def test_manual_tags_and_cross_repository_aliases_are_not_touched(self):
        metadata = self.inventory.images[image_id('c')]
        for additional in (IMAGE_REPOSITORY + ':keep-for-debugging', 'other.example/project@' + image_id('c')):
            metadata['RepoTags'] = [reference('c'), additional]
            self.assertEqual(self.cleanup(), 0)
        self.assertEqual(self.inventory.removed, [])

    def test_ambiguous_multiple_digests_are_left_untouched(self):
        self.inventory.images[image_id('c')]['RepoDigests'].append(reference('d'))
        self.assertEqual(self.cleanup(), 0)

    def test_invalid_container_inventory_aborts_before_removal(self):
        self.inventory.invalid_container = True
        with self.assertRaisesRegex(DeploymentError, 'cleanup refused'):
            self.cleanup()
        self.assertEqual(self.inventory.removed, [])

    def test_inspection_error_is_sanitized_and_does_not_delete_anything(self):
        self.inventory.fail_inspect = True
        with self.assertRaisesRegex(DeploymentError, '^Docker step failed: image$'):
            self.cleanup()
        self.assertEqual(self.inventory.removed, [])

    def test_in_use_race_or_removal_failure_is_best_effort_without_force(self):
        self.inventory.fail_remove = True
        self.assertEqual(self.cleanup(), 0)
        self.assertEqual(self.inventory.removed, [])
        self.assertTrue(any('Could not remove' in call.args[0] for call in self.log.call_args_list))

    def test_sandbox_never_inventories_or_removes_host_images(self):
        sandbox = Deployer(self.root / 'sandbox', run=self.inventory)
        self.assertEqual(sandbox.cleanup_images(reference('a'), image_id('b')), 0)
        self.assertEqual(self.inventory.calls, [])

    def test_current_and_previous_canonical_ids_protect_digest_aliases(self):
        self.inventory.rows.append({'Repository': IMAGE_REPOSITORY, 'Digest': image_id('d'), 'ID': image_id('a')})
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.inventory.removed, [reference('c')])

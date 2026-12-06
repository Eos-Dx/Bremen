"""Retention policy regression; no Docker mutation."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import retention as r

REPO = "registry.example/in_vivo/bremen"
DIGEST = "sha256:" + "a" * 64
APPROVED = "sha256:" + "b" * 64
IMAGE = "sha256:" + "c" * 64
NAME = "bremen-cd-8080-aaaaaaaaaaaa-abcdef"
ROW = {"Name": "/" + NAME, "Id": "d" * 64, "Image": IMAGE,
       "Config": {"Labels": {"bremen.cd.managed": "true"}},
       "State": {"Running": False, "Status": "exited"}}
IMG = {"Id": IMAGE, "RepoDigests": [REPO + "@" + DIGEST], "RepoTags": []}


class RetentionTests(unittest.TestCase):
    def test_managed_stopped_candidate(self):
        self.assertTrue(r.eligible_container(ROW, set(), set(), REPO, IMG))

    def test_protect_names_and_image_ids(self):
        self.assertFalse(r.eligible_container(ROW, {NAME}, set(), REPO, IMG))
        self.assertFalse(r.eligible_container(ROW, set(), {IMAGE}, REPO, IMG))

    def test_running_unmanaged_and_legacy_excluded(self):
        for changes in ({"State": {"Running": True, "Status": "running"}},
                        {"Config": {"Labels": {}}}, {"Name": "/bremen-candidate"},
                        {"Name": "/bremen-cd-8080-bbbbbbbbbbbb-abcdef"}):
            self.assertFalse(r.eligible_container({**ROW, **changes}, set(), set(), REPO, IMG))

    def test_foreign_tag_and_other_repository_excluded(self):
        for image in ({**IMG, "RepoTags": [REPO + ":latest"]},
                      {**IMG, "RepoDigests": IMG["RepoDigests"] + ["other@" + DIGEST]},
                      {**IMG, "RepoDigests": []}):
            self.assertFalse(r.repository_image(image, REPO))

    def test_image_refs_and_approval_protected(self):
        self.assertTrue(r.eligible_image(IMG, REPO, set(), set(), APPROVED))
        self.assertFalse(r.eligible_image(IMG, REPO, {IMAGE}, set(), APPROVED))
        self.assertFalse(r.eligible_image(IMG, REPO, set(), {IMAGE}, APPROVED))
        self.assertFalse(r.eligible_image(IMG, REPO, set(), set(), DIGEST))

    def test_transaction_never_touches_docker(self):
        with (patch.object(r.c.TXN.__class__, "exists", return_value=True),
              patch.object(r.c, "docker") as docker, self.assertRaises(r.c.Blocked)):
            r.retain({}, {}, True)
        docker.assert_not_called()

    def test_missing_previous_fails_closed(self):
        with self.assertRaises(r.c.Blocked):
            r.protected({"active": {}, "previous": None})

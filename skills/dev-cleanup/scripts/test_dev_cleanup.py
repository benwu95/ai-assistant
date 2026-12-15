#!/usr/bin/env python3
"""Unit tests for dev_cleanup.py."""

import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import dev_cleanup as dc  # noqa: E402

HOUR = 3600


def ctx(cutoff=None, **overrides):
    base = {
        "cutoff": time.time() + HOUR if cutoff is None else cutoff,
        "window": 24.0,
        "cwds": {},
        "container_paths": [],
        "temp_roots": dc.temp_roots(),
        "docker": False,
    }
    return {**base, **overrides}


def codes(item):
    return [r["code"] for r in item["reasons"]]


def stamp(hours_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(time.time() - hours_ago * HOUR))


def container(name="c1", running=False, hours_ago=100, labels=None, image="sha256:img"):
    return {
        "Id": name + "-id",
        "Name": "/" + name,
        "Image": image,
        "Created": stamp(hours_ago),
        "Config": {"Image": "postgres:16", "Labels": labels or {}},
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "StartedAt": stamp(hours_ago),
            "FinishedAt": "0001-01-01T00:00:00Z" if running else stamp(hours_ago),
        },
        "Mounts": [],
    }


class TestPrimitives(unittest.TestCase):

    def test_parse_size(self):
        self.assertEqual(dc.parse_size("250B"), 250)
        self.assertEqual(dc.parse_size("8.192kB"), 8192)
        self.assertEqual(dc.parse_size("13.6MB"), 13_600_000)
        self.assertEqual(dc.parse_size("1.09GB"), 1_090_000_000)
        self.assertIsNone(dc.parse_size("N/A"))
        self.assertIsNone(dc.parse_size(None))

    def test_format_size(self):
        self.assertEqual(dc.format_size(None), "-")
        self.assertEqual(dc.format_size(250), "250B")
        self.assertEqual(dc.format_size(58_000_000), "58.0MB")
        self.assertEqual(dc.format_size(21_360_000_000), "21.36GB")

    def test_parse_time_formats(self):
        expected = datetime(2026, 12, 11, 14, 30, 6, tzinfo=timezone.utc).timestamp()
        self.assertEqual(dc.parse_time("2026-12-11T14:30:06.297259384Z"), expected)
        self.assertEqual(dc.parse_time("2026-12-11 14:30:06.532608137 +0000 UTC"), expected)
        self.assertEqual(dc.parse_time("2026-12-11 22:30:06 +0800 CST"), expected)
        self.assertEqual(dc.parse_time("2026-12-11T22:30:06+08:00"), expected)
        self.assertLess(dc.parse_time("0001-01-01T00:00:00Z"), 0)
        self.assertIsNone(dc.parse_time("7 weeks ago"))
        self.assertIsNone(dc.parse_time(None))

    def test_is_recent_treats_unreadable_age_as_recent(self):
        cutoff = time.time() - 24 * HOUR
        self.assertTrue(dc.is_recent([stamp(1)], cutoff))
        self.assertFalse(dc.is_recent([stamp(48), "0001-01-01T00:00:00Z"], cutoff))
        self.assertTrue(dc.is_recent(["garbage", None], cutoff))

    def test_is_inside(self):
        self.assertTrue(dc.is_inside("/a/b/c", "/a/b"))
        self.assertTrue(dc.is_inside("/a/b", "/a/b"))
        self.assertFalse(dc.is_inside("/a/bc", "/a/b"))

    def test_resource_state_and_owner_waiver(self):
        reasons = [dc.recent_reason(24), dc.reason(dc.REVIEW, "dirty", "dirty")]
        self.assertEqual(dc.resource("x", "worktree", reasons)["state"], dc.IN_USE)
        owned = dc.resource("x", "worktree", reasons, owned=True)
        self.assertEqual(owned["state"], dc.REVIEW)
        self.assertEqual(codes(owned), ["dirty"])
        self.assertEqual(dc.resource("x", "worktree", [])["state"], dc.REMOVABLE)

    def test_normalize_id(self):
        self.assertEqual(dc.normalize_id("buildcache"), "buildcache")
        self.assertEqual(dc.normalize_id("image:redis:8"), "image:redis:8")
        self.assertEqual(dc.normalize_id("worktree:/tmp/x"), "worktree:" + os.path.realpath("/tmp/x"))
        self.assertEqual(dc.normalize_id("/tmp/x"), "worktree:" + os.path.realpath("/tmp/x"))
        with self.assertRaises(ValueError):
            dc.normalize_id("something")

    def test_parse_worktree_list(self):
        text = (
            "worktree /repo\nHEAD aaa\nbranch refs/heads/main\n\n"
            "worktree /tmp/wt1\nHEAD bbb\ndetached\nlocked in use by agent\n\n"
            "worktree /tmp/wt2\nHEAD ccc\nbranch refs/heads/x\nlocked\nprunable gitdir file points to non-existent location\n"
        )
        entries = dc.parse_worktree_list(text)
        self.assertEqual([e["worktree"] for e in entries], ["/repo", "/tmp/wt1", "/tmp/wt2"])
        self.assertIs(entries[1]["detached"], True)
        self.assertEqual(entries[1]["locked"], "in use by agent")
        self.assertIs(entries[2]["locked"], True)
        self.assertIn("prunable", entries[2])


class TestDockerClassification(unittest.TestCase):

    def setUp(self):
        self.ctx = ctx(cutoff=time.time() - 24 * HOUR)

    def classify(self, target, others=()):
        return dc.classify_container(target, [target, *others], {}, self.ctx)

    def test_running_container_is_in_use(self):
        item = self.classify(container(running=True))
        self.assertEqual(item["state"], dc.IN_USE)
        self.assertIn("running", codes(item))

    def test_recently_stopped_container_is_in_use_unless_owned(self):
        target = container(hours_ago=1, labels={"org.testcontainers.session-id": "s1"})
        self.assertEqual(self.classify(target)["state"], dc.IN_USE)
        owned = dc.classify_container(target, [target], {}, self.ctx, {"container:c1"})
        self.assertEqual(owned["state"], dc.REMOVABLE)

    def test_unlabeled_stopped_container_needs_review(self):
        item = self.classify(container())
        self.assertEqual(item["state"], dc.REVIEW)
        self.assertEqual(codes(item), ["unowned"])

    def test_compose_container_follows_its_project_directory(self):
        with tempfile.TemporaryDirectory() as project:
            kept = self.classify(container(labels={dc.COMPOSE_DIR_LABEL: project}))
            self.assertEqual(kept["state"], dc.REVIEW)
            self.assertEqual(codes(kept), ["compose-project"])
        gone = self.classify(container(labels={dc.COMPOSE_DIR_LABEL: project}))
        self.assertEqual(gone["state"], dc.REMOVABLE)

    def test_testcontainers_orphan_is_removable(self):
        item = self.classify(container(labels={"org.testcontainers.session-id": "s1"}))
        self.assertEqual(item["state"], dc.REMOVABLE)

    def test_testcontainers_session_with_running_member_is_in_use(self):
        target = container(labels={"org.testcontainers.session-id": "s1"})
        by_label = container("ryuk", running=True, labels={"org.testcontainers.sessionId": "s1"})
        by_name = container("testcontainers-ryuk-s1", running=True)
        other = container("other", running=True, labels={"org.testcontainers.session-id": "s2"})
        self.assertIn("session", codes(self.classify(target, [by_label])))
        self.assertIn("session", codes(self.classify(target, [by_name])))
        self.assertEqual(self.classify(target, [other])["state"], dc.REMOVABLE)

    def test_running_container_paths(self):
        running = container(running=True, labels={dc.COMPOSE_DIR_LABEL: "/work/app"})
        running["Mounts"] = [
            {"Type": "bind", "Source": "/host_mnt/work/src"},
            {"Type": "volume", "Source": "/var/lib/docker/volumes/x/_data"},
        ]
        stopped = container("c2", labels={dc.COMPOSE_DIR_LABEL: "/work/other"})
        self.assertEqual(dc.running_container_paths([running, stopped]), [("c1", "/work/src"), ("c1", "/work/app")])

    def test_images(self):
        def image(image_id, tags, hours_ago=100):
            return {"Id": image_id, "RepoTags": tags, "Created": stamp(1000), "Size": 5,
                    "Metadata": {"LastTagTime": stamp(hours_ago)}}

        def classify(img, used=(), dangling=(), owned=()):
            return dc.classify_image(img, set(used), set(dangling), self.ctx, set(owned))

        untagged = image("sha256:" + "a" * 64, [])
        (item,) = classify(untagged, dangling=[untagged["Id"]])
        self.assertEqual((item["id"], item["state"], item["ref"]), ("image:" + "a" * 12, dc.REMOVABLE, untagged["Id"]))
        (item,) = classify(untagged, used=[untagged["Id"]], dangling=[untagged["Id"]])
        self.assertEqual(item["state"], dc.IN_USE)
        (item,) = classify(untagged)
        self.assertEqual(item["state"], dc.REVIEW)

        tagged = image("sha256:" + "b" * 64, ["app:test", "app:latest"])
        first, second = classify(tagged)
        self.assertEqual((first["id"], first["state"], first["ref"], first["size"]), ("image:app:test", dc.REVIEW, "app:test", None))
        self.assertEqual((second["id"], second["ref"], second["size"]), ("image:app:latest", "app:latest", None))
        (single,) = classify(image("sha256:" + "d" * 64, ["solo:1"]))
        self.assertEqual((single["id"], single["size"]), ("image:solo:1", 5))
        first, second = classify(tagged, owned=["image:app:latest"])
        self.assertEqual((first["state"], second["state"]), (dc.REVIEW, dc.REMOVABLE))
        (first, _) = classify(tagged, used=[tagged["Id"]])
        self.assertEqual(codes(first), ["container"])

        pulled_today = image("sha256:" + "c" * 64, [], hours_ago=1)
        (item,) = classify(pulled_today, dangling=[pulled_today["Id"]])
        self.assertEqual(item["state"], dc.IN_USE)

    def test_volumes(self):
        anonymous_old, anonymous_new, referenced = "a" * 64, "b" * 64, "c" * 64
        snapshot = {
            "volumes": [
                {"Name": anonymous_old, "CreatedAt": stamp(100), "Labels": {dc.ANONYMOUS_VOLUME_LABEL: ""}},
                {"Name": anonymous_new, "CreatedAt": stamp(1), "Labels": {dc.ANONYMOUS_VOLUME_LABEL: ""}},
                {"Name": referenced, "CreatedAt": stamp(100), "Labels": {dc.ANONYMOUS_VOLUME_LABEL: ""}},
                {"Name": "app_pgdata", "CreatedAt": stamp(100), "Labels": {"com.docker.compose.project": "app"}},
            ],
            "dangling_volumes": {anonymous_old, anonymous_new, "app_pgdata"},
            "usage": {"Volumes": [{"Name": anonymous_old, "Size": "54.68MB"}, {"Name": "app_pgdata", "Size": "N/A"}]},
        }
        notes = []
        items = {r["id"]: r for r in dc.scan_volumes(snapshot, self.ctx, {"volume:app_pgdata"}, notes)}
        self.assertEqual(set(items), {"volumes:anonymous", "volume:app_pgdata"})
        self.assertEqual(items["volumes:anonymous"]["names"], [anonymous_old])
        self.assertEqual(items["volumes:anonymous"]["size"], 54_680_000)
        self.assertEqual(items["volumes:anonymous"]["state"], dc.REMOVABLE)
        # A named volume stays in review even for a declared owner.
        self.assertEqual(items["volume:app_pgdata"]["state"], dc.REVIEW)
        self.assertEqual(len(notes), 2)

    def build_cache_snapshot(self):
        def record(rid, parent="", hours_ago=100, **extra):
            return {"ID": rid, "Parent": parent, "InUse": "false", "Shared": "false", "CacheType": "regular",
                    "LastUsedAt": stamp(hours_ago).replace("T", " ").replace("Z", " +0000 UTC"),
                    "CreatedAt": stamp(200), "Size": "10MB", **extra}

        return {"usage": {"BuildCache": [
            record("base"), record("mid", "base"), record("leaf", "mid"),
            record("busybase"), record("freshleaf", "busybase", hours_ago=1),
            record("sharedbase"), record("sharedleaf", "sharedbase", Shared="true"),
            record("running", InUse="true"),
            record("ageless", LastUsedAt="", CreatedAt=""),
            record("sibling", "busybase"),
        ]}}

    def test_build_cache_keeps_recent_records_and_what_they_build_on(self):
        (item,) = dc.scan_build_cache(self.build_cache_snapshot(), self.ctx)
        self.assertEqual((item["id"], item["state"]), ("buildcache", dc.REMOVABLE))
        self.assertEqual(sorted(item["ids"]), ["base", "leaf", "mid", "sibling"])
        self.assertEqual(item["size"], 40_000_000)
        self.assertEqual(dc.scan_build_cache({"usage": {}}, self.ctx), [])

    def test_build_cache_removal_targets_ids_and_reports_what_was_deleted(self):
        snapshot = self.build_cache_snapshot()
        (item,) = dc.scan_build_cache(snapshot, self.ctx)
        records = snapshot["usage"]["BuildCache"]
        # "sibling" was used after the scan, so only the base/mid/leaf chain may go.
        next(r for r in records if r["ID"] == "sibling")["LastUsedAt"] = stamp(0)
        prunes = []

        def fake_docker(*args, **_):
            if args[:2] == ("system", "df"):
                return 0, dc.json.dumps({"BuildCache": records}), ""
            self.assertEqual(args[:4], ("buildx", "prune", "--force", "--filter"))
            prunes.append(args[4])
            # Like BuildKit, delete only matching records nothing else is built on.
            wanted = set(args[4][len("id~=^("):-len(")$")].split("|"))
            parents = {r["Parent"] for r in records}
            records[:] = [r for r in records if not (r["ID"] in wanted and r["ID"] not in parents)]
            return 0, "", ""

        with mock.patch.object(dc, "docker", fake_docker):
            ok, message = dc.remove_build_cache(item, self.ctx)
        self.assertEqual((ok, message), (True, "deleted 3 of 4 record(s)"))
        self.assertEqual(prunes[0], "id~=^(base|mid|leaf)$")
        self.assertEqual(item["size"], 30_000_000)
        self.assertEqual({r["ID"] for r in records} & {"base", "mid", "leaf", "sibling"}, {"sibling"})

    def test_build_cache_removal_fails_when_records_do_not_go_away(self):
        snapshot = self.build_cache_snapshot()
        (item,) = dc.scan_build_cache(snapshot, self.ctx)

        def fake_docker(*args, **_):
            if args[:2] == ("system", "df"):
                return 0, dc.json.dumps(snapshot["usage"]), ""
            return 0, "", ""

        with mock.patch.object(dc, "docker", fake_docker):
            ok, message = dc.remove_build_cache(item, self.ctx)
        self.assertEqual((ok, message, item["size"]), (False, "deleted 0 of 4 record(s)", 0))


class TestWorktrees(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)
        self.remote = os.path.join(self.base, "remote.git")
        self.repo = os.path.join(self.base, "repos", "app")
        os.makedirs(self.repo)
        self.git(self.base, "init", "-q", "--bare", self.remote)
        self.git(self.repo, "init", "-q", "-b", "main")
        Path(self.repo, "file.txt").write_text("one\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "-m", "init")
        self.git(self.repo, "remote", "add", "origin", self.remote)
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "fetch", "-q", "origin")

    def git(self, cwd, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True, env=env).stdout

    def add_worktree(self, name="wt"):
        path = os.path.join(self.base, name)
        self.git(self.repo, "worktree", "add", "-q", "--detach", path, "HEAD")
        return path

    def classify(self, path, context=None, owned=()):
        _, entries = dc.linked_worktrees(self.repo)
        entry = next(e for e in entries if os.path.realpath(e["worktree"]) == os.path.realpath(path))
        return dc.classify_worktree(entry, self.repo, context or ctx(), set(owned))

    def args(self, **overrides):
        base = {"root": [os.path.dirname(self.repo)], "window": 0.0, "skip": ["docker"],
                "mine": [], "approve": [], "only": []}
        return argparse.Namespace(**{**base, **overrides})

    def apply(self, **overrides):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = dc.cmd_apply(self.args(**overrides))
        return code, out.getvalue()

    def test_clean_pushed_idle_worktree_is_removable(self):
        item = self.classify(self.add_worktree())
        self.assertEqual((item["state"], item["reasons"]), (dc.REMOVABLE, []))
        self.assertGreater(item["size"], 0)

    def test_scan_leaves_git_metadata_untouched(self):
        path = self.add_worktree()
        admin = self.git(path, "rev-parse", "--absolute-git-dir").strip()
        index = os.path.join(admin, "index")
        os.utime(os.path.join(path, "file.txt"), (1, 1))
        for target in (index, admin):
            os.utime(target, (1, 1))
        self.classify(path)
        self.assertEqual((os.stat(index).st_mtime, os.stat(admin).st_mtime), (1, 1))

    def test_change_inside_window_is_in_use_unless_owned(self):
        path = self.add_worktree()
        recent = ctx(cutoff=time.time() - HOUR)
        self.assertEqual(codes(self.classify(path, recent)), ["recent"])
        self.assertEqual(self.classify(path, recent, owned=["worktree:" + path])["state"], dc.REMOVABLE)

    def test_untracked_file_needs_review(self):
        path = self.add_worktree()
        Path(path, "scratch.py").write_text("x\n")
        item = self.classify(path)
        self.assertEqual((item["state"], codes(item)), (dc.REVIEW, ["dirty"]))
        self.assertIn("scratch.py", item["reasons"][0]["text"])
        self.assertEqual(self.classify(path, owned=["worktree:" + path])["state"], dc.REVIEW)

    def test_unpushed_commit_needs_review(self):
        path = self.add_worktree()
        Path(path, "file.txt").write_text("two\n")
        self.git(path, "commit", "-q", "-am", "local only")
        self.assertEqual(codes(self.classify(path)), ["unpushed"])

    def test_operation_in_progress_needs_review(self):
        path = self.add_worktree()
        admin = self.git(path, "rev-parse", "--absolute-git-dir").strip()
        Path(admin, "MERGE_HEAD").write_text("0" * 40 + "\n")
        self.assertIn("in-progress", codes(self.classify(path)))

    def test_locked_worktree_is_in_use(self):
        path = self.add_worktree()
        self.git(self.repo, "worktree", "lock", "--reason", "agent busy", path)
        item = self.classify(path, owned=["worktree:" + path])
        self.assertEqual((item["state"], codes(item)), (dc.IN_USE, ["locked"]))
        self.assertIn("agent busy", item["reasons"][0]["text"])

    def test_process_working_directory_is_in_use(self):
        path = self.add_worktree()
        proc = subprocess.Popen(["sleep", "30"], cwd=os.path.join(path))
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        item = self.classify(path, ctx(cwds=dc.process_cwds()))
        self.assertEqual((item["state"], codes(item)), (dc.IN_USE, ["process"]))
        self.assertIn(str(proc.pid), item["reasons"][0]["text"])

    def test_running_container_mount_is_in_use(self):
        path = self.add_worktree()
        item = self.classify(path, ctx(container_paths=[("api", os.path.join(path, "src"))]))
        self.assertEqual(codes(item), ["container"])

    def test_outside_temp_needs_review_unless_owned(self):
        path = self.add_worktree()
        elsewhere = ctx(temp_roots=["/nonexistent-temp-root"])
        self.assertEqual(codes(self.classify(path, elsewhere)), ["outside-temp"])
        self.assertEqual(self.classify(path, elsewhere, owned=["worktree:" + path])["state"], dc.REMOVABLE)

    def test_missing_directory_is_prunable(self):
        path = self.add_worktree()
        subprocess.run(["rm", "-rf", path], check=True)
        item = self.classify(path)
        self.assertEqual(item["state"], dc.REMOVABLE)
        self.assertTrue(item["prunable"])
        code, out = self.apply()
        self.assertEqual(code, 0, out)
        self.assertEqual(dc.linked_worktrees(self.repo)[1], [])

    def test_discover_repos_dedupes_and_finds_extra_paths(self):
        path = self.add_worktree()
        repos = dc.discover_repos([os.path.dirname(self.repo)])
        self.assertEqual(list(repos.values()), [self.repo])
        self.assertEqual(list(dc.discover_repos([], [path])), list(repos))

    def test_apply_removes_only_removable_worktrees(self):
        clean, dirty = self.add_worktree("clean"), self.add_worktree("dirty")
        Path(dirty, "scratch.py").write_text("x\n")
        code, out = self.apply()
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(clean))
        self.assertTrue(os.path.exists(os.path.join(dirty, "scratch.py")))
        self.assertIn("1 resource(s) still need a decision", out)

    def test_apply_approve_removes_dirty_worktree(self):
        dirty = self.add_worktree("dirty")
        Path(dirty, "scratch.py").write_text("x\n")
        code, out = self.apply(approve=[dirty])
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(dirty))

    def test_apply_mine_limits_scope_and_skips_window(self):
        mine, other = self.add_worktree("mine"), self.add_worktree("other")
        code, out = self.apply(window=24.0, mine=["worktree:" + mine])
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(mine))
        self.assertTrue(os.path.exists(other))

    def test_apply_reports_named_ids_it_keeps(self):
        locked = self.add_worktree("locked")
        self.git(self.repo, "worktree", "lock", locked)
        code, out = self.apply(mine=[locked], approve=[locked, os.path.join(self.base, "absent")])
        self.assertEqual(code, 1)
        self.assertTrue(os.path.exists(locked))
        self.assertIn("kept        worktree:" + locked, out)
        self.assertIn("not found   worktree:" + os.path.join(self.base, "absent"), out)

    def test_apply_rechecks_before_removing(self):
        path = self.add_worktree()
        item = self.classify(path)
        Path(path, "late.py").write_text("x\n")
        ok, message = dc.remove_worktree(item, ctx(), set(), set())
        self.assertFalse(ok)
        self.assertIn("state changed since the scan", message)
        self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()

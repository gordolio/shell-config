#!/usr/bin/env python3
"""Tests for gh-guard.py. Run: python3 claude/test_gh_guard.py"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))
HOOK = os.path.join(HERE, "gh-guard.py")
spec = importlib.util.spec_from_file_location("gh_guard", HOOK)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}
os.environ.update(GIT_ENV)
guard.CONFIG_PATH = os.path.join(tempfile.gettempdir(), "gh-guard-test-missing.json")


def run(directory, *args):
    subprocess.run(["git", "-C", directory, *args], check=True, capture_output=True, text=True)


def commit(directory, name):
    with open(os.path.join(directory, name), "w") as f:
        f.write(name)
    run(directory, "add", name)
    run(directory, "commit", "-q", "-m", name)


def decide(command, cwd="/tmp"):
    decisions = guard.evaluate({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
    output = guard.decision_output(decisions)
    return output["hookSpecificOutput"]["permissionDecision"] if output else "allow"


class Repos(unittest.TestCase):
    """A bare origin, a work clone and a second clone that pushes behind its back."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="gh-guard-test-")
        root = cls.tmp.name
        cls.origin = os.path.join(root, "origin.git")
        cls.work = os.path.join(root, "work")
        other = os.path.join(root, "other")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", cls.origin], check=True)
        subprocess.run(["git", "clone", "-q", cls.origin, cls.work], check=True, capture_output=True)
        run(cls.work, "switch", "-q", "-c", "main")
        commit(cls.work, "base")
        run(cls.work, "push", "-q", "-u", "origin", "main")
        for branch in ("gordon/existing", "gordon/behind", "gordon/unfetched", "gordon/diverged",
                       "someone/feature"):
            run(cls.work, "switch", "-q", "-c", branch, "main")
            commit(cls.work, branch.replace("/", "-"))
            run(cls.work, "push", "-q", "-u", "origin", branch)
        run(cls.work, "switch", "-q", "-c", "gordon/new", "main")
        commit(cls.work, "new")
        # Local ahead of origin: a fast-forward.
        run(cls.work, "switch", "-q", "gordon/existing")
        commit(cls.work, "existing-2")
        run(cls.work, "switch", "-q", "someone/feature")
        commit(cls.work, "feature-2")
        # Origin moves ahead from another clone.
        subprocess.run(["git", "clone", "-q", cls.origin, other], check=True, capture_output=True)
        for branch in ("gordon/behind", "gordon/unfetched", "gordon/diverged"):
            run(other, "switch", "-q", branch)
            commit(other, branch.replace("/", "-") + "-remote")
            run(other, "push", "-q", "origin", branch)
        run(cls.work, "fetch", "-q", "origin", "gordon/behind", "gordon/diverged")
        run(cls.work, "switch", "-q", "gordon/diverged")
        commit(cls.work, "diverged-local")
        run(cls.work, "switch", "-q", "gordon/existing")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()


class GitPushTest(Repos):
    def assertDecision(self, expected, command, cwd=None):
        self.assertEqual(decide(command, cwd or self.work), expected, command)

    def test_new_branch_allowed(self):
        self.assertDecision("allow", "git push -u origin gordon/new")
        self.assertDecision("allow", "git push origin gordon/new")

    def test_new_branch_bare_push_denied(self):
        run(self.work, "switch", "-q", "gordon/new")
        try:
            self.assertDecision("deny", "git push")
        finally:
            run(self.work, "switch", "-q", "gordon/existing")

    def test_follow_up_fast_forward_allowed(self):
        self.assertDecision("allow", "git push")
        self.assertDecision("allow", "git push -u")
        self.assertDecision("allow", "git push origin gordon/existing")
        self.assertDecision("allow", "git push --set-upstream origin gordon/existing")

    def test_follow_up_resolves_directory(self):
        self.assertDecision("allow", f"cd {self.work} && git push", cwd="/")
        self.assertDecision("allow", f"git -C {self.work} push", cwd="/")
        self.assertDecision("allow", "cd .. && cd work && git push origin gordon/existing")
        self.assertDecision("deny", "git push", cwd="/")
        self.assertDecision("deny", "cd $SOMEWHERE && git push")

    def test_follow_up_not_fast_forward_denied(self):
        self.assertDecision("deny", "git push origin gordon/behind")
        self.assertDecision("deny", "git push origin gordon/diverged")

    def test_follow_up_remote_tip_not_fetched_denied(self):
        self.assertDecision("deny", "git push origin gordon/unfetched")

    def test_existing_non_gordon_branch_denied(self):
        self.assertDecision("deny", "git push origin someone/feature")

    def test_protected_denied(self):
        for branch in ("main", "dev", "master", "release/1.2", "staging"):
            self.assertDecision("deny", f"git push origin {branch}")
            self.assertDecision("deny", f"git push -u origin {branch}")

    def test_dangerous_flags_and_refspecs_denied(self):
        for command in (
            "git push --force",
            "git push -f origin gordon/existing",
            "git push --force-with-lease origin gordon/existing",
            "git push --force-if-includes origin gordon/existing",
            "git push origin +gordon/existing",
            "git push origin gordon/existing:main",
            "git push origin :gordon/existing",
            "git push --delete origin gordon/existing",
            "git push -d origin gordon/existing",
            "git push --mirror",
            "git push --all",
            "git push --tags",
            "git push origin --tags",
            "git push origin v1.0",
            "git push origin HEAD",
            "git push upstream gordon/existing",
            "git push origin",
            "git push origin gordon/existing gordon/new",
            "git push --no-verify origin gordon/existing",
            "git push -o ci.skip origin gordon/existing",
            "git push --repo=origin",
            "git -c push.default=matching push",
            "git -c remote.origin.push=+refs/heads/*:refs/heads/* push",
            "git --git-dir=/elsewhere push origin gordon/existing",
        ):
            self.assertDecision("deny", command)

    def test_injection_in_chains_denied(self):
        for command in (
            "git push origin gordon/existing && git push --force origin main",
            "git push; git push origin main",
            "echo ok | git push -f",
            "git status\ngit push --force",
            "(git push origin gordon/existing) || git push --delete origin gordon/x",
            "echo $(git push --force)",
            "echo `git push --force`",
            "bash -c 'git push --force'",
            "sh -lc \"git push origin main\"",
            "eval git push --force",
            "env FOO=1 git push --force",
            "sudo -u root git push --force",
            "echo gordon/existing | xargs git push origin",
            "if true; then git push --force; fi",
            "bash <<EOF\ngit push --force\nEOF",
            "/usr/bin/git push --force",
            "gi''t pu''sh --force",
        ):
            self.assertDecision("deny", command)

    def test_deny_beats_ask_in_one_line(self):
        self.assertDecision("deny", "gh release create v1; git push --force")

    def test_other_git_commands_untouched(self):
        self.assertDecision("allow", "git status && git log --oneline -3")
        self.assertDecision("allow", "git commit -m 'push the button'")
        self.assertDecision("allow", "cat <<'EOF'\ngit push --force\nEOF")

    def test_bare_push_with_matching_default_denied(self):
        run(self.work, "config", "push.default", "matching")
        try:
            self.assertDecision("deny", "git push")
            self.assertDecision("allow", "git push origin gordon/existing")
        finally:
            run(self.work, "config", "--unset", "push.default")

    def test_push_remote_elsewhere_denied(self):
        run(self.work, "config", "remote.pushDefault", "elsewhere")
        try:
            self.assertDecision("deny", "git push")
        finally:
            run(self.work, "config", "--unset", "remote.pushDefault")

    def test_push_refspec_config_denied(self):
        run(self.work, "config", "remote.origin.push", "+refs/heads/*:refs/heads/*")
        try:
            self.assertDecision("deny", "git push origin gordon/existing")
        finally:
            run(self.work, "config", "--unset", "remote.origin.push")


class PrReviewTest(unittest.TestCase):
    def test_allowed(self):
        for command in (
            "gh pr review 123 --approve",
            "gh pr review --approve",
            "gh pr review 123 -a",
            "gh pr review 123 --approve --body 'LGTM'",
            "gh pr review 123 --approve -b LGTM --repo mavely/mft-api",
            "gh pr review https://github.com/o/r/pull/1 --approve -R o/r",
            "gh pr review 123 --approve --body-file /tmp/body.md",
            "gh pr review 123 --approve --body=LGTM",
            "gh pr review 123 --comment -b 'nit: rename'",
            "gh pr review 123 -c --body-file - <<'EOF'\nlooks fine\nEOF",
            "gh pr review 123 --approve -b '--request-changes'",
        ):
            self.assertEqual(decide(command), "allow", command)

    def test_denied(self):
        for command in (
            "gh pr review 123 --request-changes -b no",
            "gh pr review 123 -r -b no",
            "gh pr review 123 --approve --request-changes",
            "gh pr review 123 --approve --comment -b x",
            "gh pr review 123",
            "gh pr review 123 --comment",
            "gh pr review 123 --approve=false",
            "gh pr review 1 2 --approve",
            "gh pr review 123 --approve --body",
            "gh pr review 123 --approve -bLGTM",
            "gh pr review 123 --approve -- -r",
            "gh -R o/r pr review 123 --approve",
            "gh pr review 1 --approve; gh pr review 1 --request-changes -b x",
            "gh pr review 1 --approve && bash -c 'gh pr review 2 -r -b x'",
        ):
            self.assertEqual(decide(command), "deny", command)


class PrEditTest(unittest.TestCase):
    def test_edit_allowed(self):
        for command in (
            "gh pr edit 5218 --base gordon/cce-734-03-connectable-platform-casing",
            "gh pr edit --base gordon/stack-2",
            "gh pr edit 5218 -B gordon/stack-2",
            "gh pr edit 5218 --base=dev",
            "gh pr edit 5218 -Bdev",
            "gh pr edit https://github.com/o/r/pull/1 --base dev -R o/r",
            "gh pr edit 5218 --base dev --repo mavely/mft-api",
            "gh pr edit 5218 --body-file /tmp/body.md",
            "gh pr edit 5218 -F /tmp/body.md",
            "gh pr edit 5218 --body-file=/tmp/body.md",
            "gh pr edit 5218 -F/tmp/body.md",
            "gh pr edit 5218 --body-file - <<'EOF'\nnew body\nEOF",
            "gh pr edit 5218 -F -",
            "gh pr edit 5218 --title 'new title'",
            "gh pr edit 5218 -t 'new title'",
            "gh pr edit 5218 --title='new title'",
            "gh pr edit 5218 --base dev --body-file /tmp/b.md --title 'T'",
            "gh pr edit 5218 -t T -F /tmp/b.md -B dev -R o/r",
            "gh pr edit 5218 --attach /tmp/a.png",
            "gh pr edit 5218 --attach=/tmp/a.png",
            "gh pr edit 5218 --attach /tmp/a.png --attach /tmp/b.mp4",
            "gh pr edit 5218 --attach './a.png#Alt text'",
            "gh pr edit 5218 --attach=./a.png#alt",
            "gh pr edit 5218 --attach /tmp/a.png --body-file /tmp/b.md",
        ):
            self.assertEqual(decide(command), "allow", command)

    def test_other_edits_denied(self):
        for command in (
            "gh pr edit 5218 --body 'new body'",
            "gh pr edit 5218 -b 'new body'",
            "gh pr edit 5218 -bnew",
            "gh pr edit 5218 --add-label bug",
            "gh pr edit 5218 --remove-label bug",
            "gh pr edit 5218 --add-reviewer someone",
            "gh pr edit 5218 --remove-reviewer someone",
            "gh pr edit 5218 --add-assignee someone",
            "gh pr edit 5218 --add-project p",
            "gh pr edit 5218 --milestone m1",
            "gh pr edit 5218 --base dev --body x",
            "gh pr edit 5218 --title T --add-label bug",
            "gh pr edit 5218 --body-file /tmp/b.md --add-reviewer x",
            "gh pr edit 5218",
            "gh pr edit 5218 -R o/r",
            "gh pr edit 5218 --base",
            "gh pr edit 5218 --title",
            "gh pr edit 5218 --body-file",
            "gh pr edit 5218 --attach",
            "gh pr edit 5218 --attach ''",
            "gh pr edit 5218 --attach=",
            "gh pr edit 5218 --attach --title",
            "gh pr edit 5218 --attach -x.png",
            "gh pr edit 5218 --attach /tmp/a.png --add-label bug",
            "gh pr edit 1 2 --attach /tmp/a.png",
            "gh pr edit 5218 --base dev --base main",
            "gh pr edit 5218 --title a --title b",
            "gh pr edit 5218 -F a.md --body-file b.md",
            "gh pr edit 1 2 --base dev",
            "gh pr edit 1 2 --title T",
            "gh pr edit 5218 --base --title",
            "gh pr edit 5218 --base ../x",
            "gh pr edit 5218 --base 'dev;rm'",
            "gh pr edit 5218 --base ''",
            "gh pr edit 5218 --body-file ''",
            "gh pr edit 5218 --body-file --title",
            "gh -R o/r pr edit 5218 --base dev",
            "gh pr edit 5218 --base dev; gh pr edit 5218 --add-label x",
            "gh pr edit 5218 --base dev && bash -c 'gh pr edit 1 --body x'",
        ):
            self.assertEqual(decide(command), "deny", command)

    def test_sibling_pr_commands_unchanged(self):
        self.assertEqual(decide("gh pr view 5218"), "allow")
        self.assertEqual(decide("gh pr diff 5218"), "allow")


class ApiReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gh-guard-api-")
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def write_json(self, name, body):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(body if isinstance(body, str) else json.dumps(body))
        return name

    def test_allowed(self):
        self.write_json("pending.json", {"body": "x", "comments": [{"path": "a.ts", "line": 3, "body": "nit"}]})
        self.write_json("comment.json", {"event": "COMMENT", "comments": []})
        endpoint = "repos/mavely/mft-api/pulls/42/reviews"
        for command in (
            f"gh api {endpoint} -X POST --input pending.json",
            f"gh api --method POST {endpoint} --input comment.json",
            f"gh api -XPOST /{endpoint} --input=comment.json",
            f"gh api {endpoint} -f event=COMMENT -f body=hi",
            f"gh api {endpoint} -f body=hi -F 'comments[][path]=a.ts' -F 'comments[][line]=3'",
            f"gh api {endpoint} -fevent=COMMENT",
            f"gh api repos/{{owner}}/{{repo}}/pulls/42/reviews --input pending.json --jq .id",
        ):
            self.assertEqual(decide(command, self.dir), "allow", command)

    def test_denied(self):
        self.write_json("approve.json", {"event": "APPROVE"})
        self.write_json("changes.json", {"event": "REQUEST_CHANGES", "body": "no"})
        self.write_json("list.json", [{"event": "COMMENT"}])
        self.write_json("broken.json", "{not json")
        endpoint = "repos/mavely/mft-api/pulls/42/reviews"
        for command in (
            f"gh api {endpoint} -f event=APPROVE",
            f"gh api {endpoint} -F event=REQUEST_CHANGES -f body=no",
            f"gh api {endpoint} -fevent=APPROVE",
            f"gh api {endpoint} --field=event=APPROVE",
            f"gh api {endpoint} -F event=@approve.json",
            f"gh api {endpoint} -f 'event[]=APPROVE'",
            f"gh api {endpoint} -X POST --input approve.json",
            f"gh api {endpoint} --input changes.json",
            f"gh api {endpoint} --input list.json",
            f"gh api {endpoint} --input broken.json",
            f"gh api {endpoint} --input missing.json",
            f"gh api {endpoint} --input - <<'EOF'\n{{\"event\": \"COMMENT\"}}\nEOF",
            f"gh api {endpoint} -X PUT -f event=COMMENT",
            f"gh api {endpoint} -X GET -X POST -f event=APPROVE",
            f"gh api {endpoint} -H 'X-HTTP-Method-Override: PUT' -f body=x",
            f"gh api {endpoint} --hostname evil.example.com -f body=x",
            f"gh api {endpoint}/7/events -f event=APPROVE",
            f"gh api '{endpoint}?event=APPROVE' -X POST",
            f"gh api {endpoint} -f event=COMMENT; gh api {endpoint} -f event=APPROVE",
            "gh api graphql -f query='mutation { addPullRequestReview(input: {event: APPROVE}) { clientMutationId } }'",
        ):
            self.assertEqual(decide(command, self.dir), "deny", command)

    def test_other_api_writes_denied(self):
        for command in (
            "gh api repos/o/r/pulls/42/merge -X PUT",
            "gh api repos/o/r/issues/1/comments -f body=x",
            "gh api repos/o/r/pulls/42/comments -f body=x",
        ):
            self.assertEqual(decide(command, self.dir), "deny", command)

    def test_reads_allowed(self):
        self.assertEqual(decide("gh api repos/o/r/pulls/42/reviews", self.dir), "allow")
        # Existing behaviour: any -f counts as an "api write" and is blocked, even with -X GET.
        self.assertEqual(decide("gh api repos/o/r/pulls/42/reviews -X GET -f per_page=100", self.dir), "deny")


class ApiReplyTest(unittest.TestCase):
    reply = "repos/mavely/mft-api/pulls/42/comments/987654/replies"

    def test_allowed(self):
        for command in (
            f"gh api {self.reply} -f body='thanks, fixed'",
            f"gh api -X POST {self.reply} -f body=hi",
            f"gh api --method POST /{self.reply} -F body=hi",
            f"gh api {self.reply} --raw-field body=hi",
            f"gh api {self.reply} --field body=@reply.md",
            f"gh api {self.reply} -fbody=hi",
            f"gh api repos/{{owner}}/{{repo}}/pulls/42/comments/987654/replies -f body=hi",
            f"gh api {self.reply} --input reply.json",
            f"gh api {self.reply} -X POST --input - <<'EOF'\n{{\"body\": \"hi\"}}\nEOF",
            f"gh api {self.reply} -f body=hi --jq .id",
        ):
            self.assertEqual(decide(command), "allow", command)

    def test_denied(self):
        for command in (
            f"gh api {self.reply} -f body=hi -H 'X-HTTP-Method-Override: DELETE'",
            f"gh api {self.reply} -f body=hi --header 'Accept: x'",
            f"gh api {self.reply} -f body=hi --hostname evil.example.com",
            f"gh api -X PUT {self.reply} -f body=hi",
            f"gh api -X PATCH {self.reply} -f body=hi",
            f"gh api -X DELETE {self.reply}",
            f"gh api -X GET -X POST {self.reply} -f body=hi",
            f"gh api -X POST {self.reply}",
            f"gh api {self.reply} -f body=hi -f in_reply_to=1",
            f"gh api {self.reply} -f event=COMMENT",
            f"gh api {self.reply} -f body=hi extra",
            f"gh api {self.reply} -f body=hi --paginate",
            "gh api repos/o/r/pulls/42/comments/987654/replies/1 -f body=hi",
            "gh api repos/o/r/pulls/x/comments/1/replies -f body=hi",
            "gh api repos/o/r/pulls/42/comments/1/replies?x=1 -f body=hi",
            "gh api repos/o/r/pulls/42/comments -f body=hi",
            "gh api repos/o/r/issues/42/comments/1/replies -f body=hi",
            "gh api -X PATCH repos/o/r/pulls/comments/987654 -f body=edited",
            "gh api -X DELETE repos/o/r/pulls/comments/987654",
            f"gh api {self.reply} -f body=hi; gh api -X DELETE repos/o/r/pulls/comments/1",
        ):
            self.assertEqual(decide(command), "deny", command)


class ApiThreadMutationTest(unittest.TestCase):
    def mutation(self, body, extra="-f threadId=PRRT_kwDOabc"):
        return f"gh api graphql -f query='{body}' {extra}"

    def test_allowed(self):
        resolve = "mutation($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { thread { isResolved } } }"
        for command in (
            self.mutation(resolve),
            self.mutation(resolve, "-F threadId=PRRT_kwDOabc"),
            self.mutation(resolve.replace("resolve", "unresolve")),
            self.mutation('mutation { resolveReviewThread(input: {threadId: "PRRT_x"}) { thread { id } } }', ""),
            self.mutation("mutation Resolve($threadId: ID!) { a: resolveReviewThread(input: {threadId: $threadId}) { thread { id } } "
                          "b: unresolveReviewThread(input: {threadId: $threadId}) { thread { id } } }"),
            self.mutation("mutation { resolveReviewThread(input: {threadId: \"a(b\"}) { thread { id } } }", ""),
            "gh api graphql -X POST --raw-field query='mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } } }'",
            "gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } } }' --jq .data",
        ):
            self.assertEqual(decide(command), "allow", command)

    def test_denied(self):
        resolve = "resolveReviewThread(input: {threadId: $threadId}) { thread { id } }"
        for command in (
            self.mutation("mutation($threadId: ID!) { " + resolve + " addComment(input: {subjectId: $threadId, body: \"x\"}) { clientMutationId } }"),
            self.mutation("mutation($threadId: ID!) { addComment(input: {subjectId: $threadId, body: \"x\"}) { clientMutationId } " + resolve + " }"),
            self.mutation("mutation { deleteRef(input: {refId: \"x\"}) { clientMutationId } }", ""),
            self.mutation("mutation { resolveReviewThread: deleteRef(input: {refId: \"x\"}) { clientMutationId } }", ""),
            self.mutation("mutation { addPullRequestReview(input: {event: APPROVE}) { clientMutationId } }", ""),
            self.mutation("mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } } } mutation { deleteRef(input: {}) { clientMutationId } }", ""),
            self.mutation("mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } } } query { viewer { login } }", ""),
            self.mutation("mutation { ...F } fragment F on Mutation { deleteRef(input: {}) { clientMutationId } }", ""),
            self.mutation("mutation { resolveReviewThread @include(if: true) { thread { id } } }", ""),
            self.mutation("mutation { viewerThing }", ""),
            self.mutation("mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } }", ""),
            self.mutation("mutation { }", ""),
            self.mutation("mutation { " + resolve + " }", "-f threadId=x -H 'X-Foo: bar'"),
            self.mutation("mutation { " + resolve + " }", "-f threadId=x --hostname evil.example.com"),
            self.mutation("mutation { " + resolve + " }", "-X PUT -f threadId=x"),
            self.mutation("mutation { " + resolve + " }", "-f query='mutation { deleteRef(input: {}) { clientMutationId } }'"),
            "gh api graphql -f query=@thread.graphql",
            "gh api graphql --input query.json",
            "gh api graphql -f query='mutation { " + resolve + " }' --input q.json",
            "gh api graphql -f query='mutation { " + resolve + " }' extra",
            "gh api graphql -f query='mutation { " + resolve + " }'; gh api graphql -f query='mutation { deleteRef(input: {}) { clientMutationId } }'",
        ):
            self.assertEqual(decide(command), "deny", command)

    def test_read_only_query_still_allowed(self):
        self.assertEqual(decide("gh api graphql -f query='query { viewer { login } }'"), "allow")
        self.assertEqual(
            decide("gh api graphql -F owner='{owner}' -f query='query($owner: String!) { repository(owner: $owner, name: \"r\") { id } }'"),
            "allow")

    def test_graphql_parser_ambiguity_denied(self):
        for document in ("", "mutation", "mutation {", "{ resolveReviewThread() }", "mutation { a }",
                         "mutation { resolveReviewThread( }", "mutation { resolveReviewThread() ) }",
                         "mutation { : resolveReviewThread() }"):
            self.assertIsNone(guard.graphql_mutation_fields(document), document)
        self.assertEqual(guard.graphql_mutation_fields("mutation { x: resolveReviewThread(a: {b: 1}) { id } }"),
                         ["resolveReviewThread"])
        self.assertEqual(guard.graphql_mutation_fields(
            'mutation { # deleteRef(x)\n resolveReviewThread(a: "deleteRef(") { id } }'), ["resolveReviewThread"])
        self.assertEqual(guard.graphql_mutation_fields(
            'mutation { resolveReviewThread(a: """x\ndeleteRef(""") { id } deleteRef(a: 1) { id } }'),
            ["resolveReviewThread", "deleteRef"])


class GhStackTest(unittest.TestCase):
    def test_unstack_allowed(self):
        for command in ("gh stack unstack 7", "gh stack delete 7", "gh stack unstack 5407"):
            self.assertEqual(decide(command), "allow", command)

    def test_unstack_denied(self):
        for command in (
            "gh stack unstack",
            "gh stack delete",
            "gh stack unstack --local",
            "gh stack unstack --local 7",
            "gh stack unstack 7 --local",
            "gh stack delete --local 7",
            "gh stack unstack feature-branch",
            "gh stack unstack 7a",
            "gh stack unstack 7 8",
            "gh stack unstack -- 7",
            "gh stack unstack https://github.com/o/r/pull/7",
            "gh -R o/r stack unstack 7",
            "gh stack unstack 7; gh stack unstack",
        ):
            self.assertEqual(decide(command), "deny", command)

    def test_link_allowed(self):
        for command in (
            "gh stack link 5407 5408",
            "gh stack link 5407",
            "gh stack link https://github.com/mavely/mavely-next/pull/5407 https://github.com/mavely/mavely-next/pull/5408",
            "gh stack link 5407 https://github.com/mavely/mavely-next/pull/5408",
        ):
            self.assertEqual(decide(command), "allow", command)

    def test_link_denied(self):
        for command in (
            "gh stack link",
            "gh stack link gordon/cce-1-01-slice",
            "gh stack link 5407 gordon/cce-1-02-slice",
            "gh stack link --open 5407 5408",
            "gh stack link 5407 5408 --open",
            "gh stack link --no-atomic 5407",
            "gh stack link --base dev 5407",
            "gh stack link -R o/r 5407",
            "gh stack link https://example.com/o/r/pull/5",
            "gh stack link https://github.com/o/r/issues/5",
            "gh stack link https://github.com/o/r/pull/5/files",
            "gh stack link 5407 -- gordon/x",
            "gh -R o/r stack link 5407",
            "gh stack link 5407; gh stack link --open 5407",
        ):
            self.assertEqual(decide(command), "deny", command)

    def test_other_subcommands_unchanged(self):
        for command in ("gh stack view", "gh stack checkout 5", "gh stack submit --draft", "gh stack push",
                        "gh stack sync", "gh stack add feature", "gh stack init --base dev",
                        "gh stack modify", "gh stack view --json"):
            self.assertEqual(decide(command), "allow", command)


class HelpFlagTest(unittest.TestCase):
    def test_help_allowed(self):
        for command in (
            "gh pr edit --help",
            "gh pr edit 5 -h",
            "gh pr edit --help 2>&1 | head",
            "gh pr edit --help 2>&1 | head -20",
            "gh pr review --help",
            "gh pr review -h",
            "gh pr review 5 --help | head",
            "gh stack unstack --help",
            "gh stack unstack -h",
            "gh stack delete --help",
            "gh stack link --help",
            "gh stack link -h 2>&1 | head",
        ):
            self.assertEqual(decide(command), "allow", command)

    def test_help_as_flag_value_not_a_bypass(self):
        for command in (
            "gh pr edit 5 --add-label --help",
            "gh pr edit 5 --body x --help",
            "gh pr review 5 --body --help",
            "gh pr review 5 --request-changes --help",
            "gh stack link --base --help 5",
            "gh stack link 5 --open --help",
            "gh stack unstack --local --help",
            "gh pr edit 5 --base dev --body x; gh pr edit 5 --body y",
        ):
            self.assertEqual(decide(command), "deny", command)


class ExistingRulesTest(unittest.TestCase):
    def test_existing_guards_denied(self):
        for command in ("gh release create v1", "gh pr merge 1 --admin", "gh repo delete o/r",
                        "gh api repos/o/r -X DELETE"):
            self.assertEqual(decide(command), "deny", command)

    def test_existing_allowed(self):
        for command in ("gh pr view 1", "gh pr create --draft --title t --body b",
                        "gh pr comment 1 --body x", "gh pr edit 1 --base main", "ls -la"):
            self.assertEqual(decide(command), "allow", command)


class HookProcessTest(unittest.TestCase):
    def hook(self, payload):
        result = subprocess.run([sys.executable, HOOK], input=json.dumps(payload),
                                capture_output=True, text=True, check=True)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def test_deny_json(self):
        output = self.hook({"tool_name": "Bash", "tool_input": {"command": "git push --force"}, "cwd": "/"})
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allow_is_silent(self):
        self.assertIsNone(self.hook({"tool_name": "Bash", "tool_input": {"command": "gh pr review 1 --approve"}}))

    def test_non_bash_ignored(self):
        self.assertIsNone(self.hook({"tool_name": "Read", "tool_input": {"file_path": "x"}}))


if __name__ == "__main__":
    unittest.main()

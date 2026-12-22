"""scripts/deploy-prod.sh against fake docker/gh/curl: the half that changes containers.

Each test builds a throwaway git checkout on `main`, a JSON state file the fakes read
and update, and runs the real script with the fakes first on PATH.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-prod.sh"
REG = "ghcr.io/createintelligens"
IMAGES = {
    "backend": "openvman-backend",
    "gateway-worker": "openvman-backend",
    "embedding": "openvman-embedding",
    "api-chat": "openvman-api",
    "api": "openvman-api",
    "avatar-pipeline": "openvman-avatar-pipeline",
    "avatar": "openvman-avatar",
    "admin": "openvman-admin",
}


def digest(tag: str) -> str:
    return "sha256:" + (tag * 64)[:64]


OLD = {image: digest("1") for image in set(IMAGES.values())}
NEW = dict(OLD, **{"openvman-avatar": digest("2"), "openvman-admin": digest("3")})
# What a bare `:latest` tag on the host resolves to; never what was running.
STRAY = digest("9")

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, re, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
state["calls"].append(args)
REG = "ghcr.io/createintelligens"

def override_digest(svc):
    try:
        text = open("docker-compose.override.yml").read()
    except FileNotFoundError:
        return None
    m = re.search(rf"^  {re.escape(svc)}:\n    image: [^@\n]+@(sha256:[0-9a-f]{{64}})$", text, re.M)
    return m.group(1) if m else None

out, err, rc = "", "", 0
if args[:3] == ["buildx", "imagetools", "inspect"]:
    image, tag = args[3].rsplit("/", 1)[1].split(":")
    d = state["registry"].get(image) if tag == state["sha"] else None
    if d: out = json.dumps(d)
    else: rc = 1
elif args[:3] == ["compose", "config", "--services"]:
    out = "\n".join(state.get("enabled") or list(state["images"]) + ["redis", "watchtower"])
elif args[:3] == ["compose", "ps", "-q"]:
    if args[3] in state["running"]: out = "cid-" + args[3]
elif args[:2] == ["compose", "up"]:
    svc = args[-1]
    d = override_digest(svc) or state["latest_tag"][svc]
    state["running"][svc] = {"digest": d}
    state["recreated"].append([svc, d])
elif args[:2] == ["compose", "stop"]:
    state["running"].pop(args[2], None)
    state["recreated"].append([args[2], "stopped"])
elif args[0] == "inspect":
    svc = args[1][4:]
    fmt = args[args.index("--format") + 1]
    d = state["running"][svc]["digest"]
    health = ("unhealthy" if d in state["bad_digests"]
              else "starting" if d in state["starting_digests"] else "healthy")
    if "RestartCount}} {{.State.Status" in fmt: out = "0 running"
    elif ".Image" in fmt: out = "img-" + svc
    elif "State.Health" in fmt: out = health
    elif "RestartCount" in fmt: out = "0"
    elif "State.Status" in fmt: out = "running"
elif args[:2] == ["image", "inspect"]:
    svc = args[2][4:]
    out = f"{REG}/{state['images'][svc]}@{state['running'][svc]['digest']}"
elif args[0] == "pull":
    pass
elif args[0] == "create":
    out = "tmp-" + args[1].split("@")[1]
elif args[0] == "cp":
    d = args[1].split(":/")[0][4:]
    if d not in state["payload_digests"]:
        err, rc = "Error response from daemon: Could not find the file /payload.sh in container x", 1
elif args[0] == "rm":
    pass
elif args[0] == "history":
    d = args[-1].split("@")[1]
    if d in state["history_fail"]: err, rc = "history failed", 1
    else: out = "COPY app /app"
else:
    err, rc = "fake docker: unexpected " + " ".join(args), 99
tmp = state_path + ".tmp"
json.dump(state, open(tmp, "w"))
os.replace(tmp, state_path)  # the test polls this file while the script runs
if out: print(out)
if err: sys.stderr.write(err + "\n")
sys.exit(rc)
'''

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
if sys.argv[1:3] == ["attestation", "verify"]:
    if "--help" in sys.argv:
        sys.exit(0 if state.get("gh_supports_attestation", True) else 1)
    digest = sys.argv[3].split("@")[1]
    ok = digest not in state.get("unattested_digests", []) and "--cert-identity" in sys.argv
    sys.exit(0 if ok else 1)
print(json.dumps(state["runs"]))
'''

FAKE_CURL = r'''#!/usr/bin/env python3
import json, os
print("502" if json.load(open(os.environ["FAKE_STATE"])).get("edge_down") else "200", end="")
'''


def runs(*specs: tuple[str, str, str | None]) -> dict:
    return {
        "workflow_runs": [
            {"name": n, "status": s, "conclusion": c, "head_branch": "main", "run_number": 1, "id": 42}
            for n, s, c in specs
        ]
    }


GREEN = runs(("Docker Publish", "completed", "success"), ("Contracts", "completed", "success"))


class DeployProdTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "docker-compose.yml").write_text("services: {}\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "docker-compose.yml")
        self.commit("init")
        self.sha = self.git("rev-parse", "HEAD")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("gh", FAKE_GH), ("curl", FAKE_CURL)):
            path = bin_dir / name
            path.write_text(body)
            path.chmod(0o755)
        self.bin = bin_dir
        self.state_path = self.tmp / "state.json"
        self.write_state(
            sha=self.sha, registry=NEW, runs=GREEN,
            running={svc: {"digest": OLD[img]} for svc, img in IMAGES.items()},
            latest_tag={svc: STRAY for svc in IMAGES},
        )

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message: str) -> None:
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", message)

    def write_state(self, **changes) -> None:
        state = {
            "images": IMAGES, "calls": [], "recreated": [], "bad_digests": [], "starting_digests": [],
            "payload_digests": [], "history_fail": [], "edge_down": False,
        }
        if self.state_path.exists():
            state.update(json.loads(self.state_path.read_text()))
        state.update(changes)
        self.state_path.write_text(json.dumps(state))

    def state(self) -> dict:
        return json.loads(self.state_path.read_text())

    def env(self, cwd: Path | None = None) -> dict:
        return dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", FAKE_STATE=str(self.state_path),
                    OPENVMAN_DIR=str(cwd or self.repo), DEPLOY_HEALTH_TIMEOUT="5",
                    DEPLOY_POLL_SECONDS="0", DEPLOY_SETTLE_SECONDS="0")

    def run_script(self, *args: str, cwd: Path | None = None, sha: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT), "--sha", sha or self.sha, *args], env=self.env(cwd),
                              capture_output=True, text=True, timeout=60)

    def override(self) -> str | None:
        path = self.repo / "docker-compose.override.yml"
        return path.read_text() if path.exists() else None

    def running(self, svc: str) -> str:
        return self.state()["running"][svc]["digest"]

    def test_dry_run_lists_only_changed_services(self) -> None:
        result = self.run_script("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would redeploy avatar admin", result.stderr)
        self.assertEqual(self.state()["recreated"], [])
        self.assertIsNone(self.override())

    def test_deploy_recreates_changed_services_and_pins_all(self) -> None:
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()["recreated"], [["avatar", NEW["openvman-avatar"]],
                                                     ["admin", NEW["openvman-admin"]]])
        text = self.override()
        for svc, image in IMAGES.items():
            self.assertIn(f"  {svc}:\n    image: {REG}/{image}@{NEW[image]}\n", text)
        self.assertIn("  watchtower:\n    profiles:", text)

    def test_ci_still_running_exits_3(self) -> None:
        self.write_state(runs=runs(("Docker Publish", "completed", "success"),
                                   ("Docker Publish", "in_progress", None)))
        self.assertEqual(self.run_script("--yes").returncode, 3)
        self.assertEqual(self.state()["recreated"], [])

    def test_no_publish_run_yet_exits_3(self) -> None:
        self.write_state(runs=runs(("Contracts", "completed", "success")))
        self.assertEqual(self.run_script("--yes").returncode, 3)

    def test_failed_ci_refuses(self) -> None:
        self.write_state(runs=runs(("Docker Publish", "completed", "cancelled")))
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1)
        self.assertIn("did not pass", result.stderr)
        self.assertEqual(self.state()["recreated"], [])

    def test_dependabot_update_failure_does_not_block_a_green_commit(self) -> None:
        state = runs(("Docker Publish", "completed", "success"),
                     ("npm_and_yarn in /frontend/app for parse5 - Update #1", "completed", "failure"))
        state["workflow_runs"][1]["path"] = "dynamic/dependabot/dependabot-updates"
        self.write_state(runs=state)
        result = self.run_script("--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_other_dynamic_failures_still_refuse(self) -> None:
        for path in ("dynamic/github-code-scanning/codeql", ".github/workflows/dependabot-updates.yml"):
            with self.subTest(path=path):
                state = runs(("Docker Publish", "completed", "success"), ("Check", "completed", "failure"))
                state["workflow_runs"][1]["path"] = path
                self.write_state(runs=state)
                self.assertEqual(self.run_script("--dry-run").returncode, 1)

    def test_unhealthy_second_service_rolls_back_to_running_digests(self) -> None:
        # 舊 override 沒釘 avatar：退回不能讓它落到本機 :latest（STRAY），要回到原本在跑的 OLD。
        before = f"services:\n  api:\n    image: {REG}/openvman-api@{OLD['openvman-api']}\n"
        (self.repo / "docker-compose.override.yml").write_text(before)
        self.write_state(bad_digests=[NEW["openvman-admin"]])
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual([svc for svc, _ in self.state()["recreated"]], ["avatar", "admin", "avatar", "admin"])
        self.assertEqual(self.running("avatar"), OLD["openvman-avatar"])
        self.assertEqual(self.running("admin"), OLD["openvman-admin"])
        text = self.override()
        self.assertIn(f"  api:\n    image: {REG}/openvman-api@{OLD['openvman-api']}\n", text)
        self.assertNotIn(f"openvman-backend@", text)  # untouched and unpinned before: stays unpinned
        self.assertIn("rolled back avatar admin", result.stderr)

    def test_edge_failure_rolls_back(self) -> None:
        self.write_state(edge_down=True)
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.running("avatar"), OLD["openvman-avatar"])
        self.assertNotIn(NEW["openvman-avatar"], self.override())

    def test_sigterm_while_waiting_rolls_back(self) -> None:
        self.write_state(starting_digests=[NEW["openvman-avatar"]])
        env = dict(self.env(), DEPLOY_HEALTH_TIMEOUT="60", DEPLOY_POLL_SECONDS="0.2")
        proc = subprocess.Popen(["bash", str(SCRIPT), "--sha", self.sha, "--yes"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 30
        while time.time() < deadline and not self.state()["recreated"]:
            time.sleep(0.1)
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=30)
        self.assertNotEqual(proc.returncode, 0, err)
        self.assertEqual(self.running("avatar"), OLD["openvman-avatar"], err)
        self.assertEqual(self.running("admin"), OLD["openvman-admin"])

    def test_unwritable_log_does_not_abort_deploy(self) -> None:
        logs = self.repo / "logs"
        (logs / "deploy-backups").mkdir(parents=True)
        (logs / "deploy-prod.log").write_text("")
        (logs / "deploy-prod.log").chmod(0o444)
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.running("admin"), NEW["openvman-admin"])

    def test_payload_image_is_refused_before_any_recreate(self) -> None:
        self.write_state(payload_digests=[NEW["openvman-admin"]])
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1)
        self.assertIn("payload", result.stderr)
        self.assertEqual(self.state()["recreated"], [])
        self.assertIsNone(self.override())

    def test_unattested_image_is_refused_before_any_recreate(self) -> None:
        # 其他分支的 workflow 也能推 :<sha> tag；沒有 main 這支 workflow 的簽章就不部署。
        self.write_state(unattested_digests=[NEW["openvman-admin"]])
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1)
        self.assertIn("attestation", result.stderr)
        self.assertEqual(self.state()["recreated"], [])
        self.assertIsNone(self.override())

    def test_old_gh_without_attestation_is_refused(self) -> None:
        self.write_state(gh_supports_attestation=False)
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1)
        self.assertIn("DEPLOY_GH_BIN", result.stderr)
        self.assertEqual(self.state()["recreated"], [])

    def test_unreadable_history_is_refused(self) -> None:
        self.write_state(history_fail=[NEW["openvman-admin"]])
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.state()["recreated"], [])

    def test_nothing_changed_pins_without_restart(self) -> None:
        self.write_state(registry=OLD)
        self.assertIn("would pin", self.run_script("--dry-run").stderr)
        self.assertIsNone(self.override())
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()["recreated"], [])
        self.assertIn(f"{REG}/openvman-backend@{OLD['openvman-backend']}", self.override())
        self.assertIn("up to date", self.run_script("--yes").stderr)

    def test_disabled_profile_service_is_left_alone(self) -> None:
        running = self.state()["running"]
        running.pop("embedding")
        self.write_state(running=running, enabled=[s for s in IMAGES if s != "embedding"],
                         registry=dict(NEW, **{"openvman-embedding": digest("4")}))
        result = self.run_script("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("embedding", [svc for svc, _ in self.state()["recreated"]])

    def test_compose_drift_is_refused(self) -> None:
        self.git("checkout", "-q", "-b", "next")
        (self.repo / "docker-compose.yml").write_text("services: {changed: {}}\n")
        self.git("add", "docker-compose.yml")
        self.commit("change compose")
        target = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.write_state(sha=target)
        result = self.run_script("--yes", sha=target)
        self.assertEqual(result.returncode, 2)
        self.assertIn("differs", result.stderr)
        self.assertEqual(self.state()["recreated"], [])

    def test_empty_or_missing_sha_value_is_a_usage_error(self) -> None:
        env = self.env()
        for args in (["--sha", ""], ["--yes", "--sha"]):
            result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, args)
        self.assertEqual(self.state()["calls"], [])

    def test_refuses_to_run_in_a_worktree(self) -> None:
        worktree = self.tmp / "wt"
        self.git("worktree", "add", "-q", "-b", "dev", str(worktree))
        result = self.run_script("--yes", cwd=worktree)
        self.assertEqual(result.returncode, 2)
        self.assertIn("worktree", result.stderr)
        self.assertEqual(self.state()["calls"], [])
        self.assertFalse((worktree / "logs").exists())


if __name__ == "__main__":
    unittest.main()

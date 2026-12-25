"""Checks for the door's startup ordering and the prompt seeder."""
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

DEPLOYMENT = (Path(__file__).parents[1] / "k8s" / "deployment.yaml").read_text()
NO_ORIGINAL = "No system prompt existed before the desk posting.\n"


class DeploymentTest(unittest.TestCase):
    def test_the_door_has_a_startup_probe_on_the_review_listener(self):
        init = DEPLOYMENT.split("      initContainers:\n", 1)[1].split("      containers:\n", 1)[0]
        sidecar = init.split("        - name: door\n", 1)[1]
        self.assertRegex(sidecar, r"(?m)^          restartPolicy: Always$")
        self.assertRegex(sidecar, r"(?m)^          startupProbe:\n            httpGet: \{ path: /health, port: review \}$")

    def test_prompt_backup_records_the_first_start_and_survives_restarts(self):
        seed = DEPLOYMENT.split("        - name: seed-reborn-config\n", 1)[1]
        script = seed.split("            - |\n", 1)[1].split("          volumeMounts:\n", 1)[0]
        script = textwrap.dedent(script).replace("/data", "data").replace("/etc/ironclaw", "etc/ironclaw")
        for original in (None, "Old system prompt.\n", "Desk character.\nDesk duties.\n"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as tmp:
                prompts = Path(tmp, "data/reborn/hosted-single-tenant/system/prompts")
                prompts.mkdir(parents=True)
                default = prompts / "default-system.md"
                if original is not None:
                    default.write_text(original)
                etc = Path(tmp, "etc/ironclaw")
                (etc / "reborn").mkdir(parents=True)
                (etc / "reborn/config.toml").touch()
                (etc / "persona").mkdir()
                (etc / "persona/SOUL.md").write_text("Desk character.\n")
                before = NO_ORIGINAL if original in (None, "Desk character.\nDesk duties.\n") else original
                for duties in ("Desk duties.\n", "Updated desk duties.\n"):
                    (etc / "persona/DUTY.md").write_text(duties)
                    subprocess.run(["sh", "-c", script], cwd=tmp, check=True)
                    self.assertEqual(default.read_text(), "Desk character.\n" + duties)
                    self.assertEqual((prompts / "before-desk.md").read_text(), before)

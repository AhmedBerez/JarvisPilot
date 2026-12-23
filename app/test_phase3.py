"""Non-blocking verification for Jarvis Phase 3.

Run with the OpenJarvis venv Python:
  python test_phase3.py

Everything uses temp directories / injected fakes: no real clicks, no
network git operations, no files written to the real workspace or store.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

import fast_actions
import git_workflow
import permissions
import task_automator


class DocBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_presentation(self) -> None:
        import doc_builder

        result = doc_builder.create_presentation(
            "Mars Colony",
            ["Water ice found", "Radiation shielding", "Greenhouses", "Power grid", "Landing pads", "Comms relay"],
            out_dir=self.out,
            filename="mars.pptx",
        )
        self.assertTrue(result["ok"], result)
        path = Path(result["path"])
        self.assertTrue(path.is_file())
        self.assertGreaterEqual(result["slides"], 3)
        from pptx import Presentation

        prs = Presentation(str(path))
        texts = " ".join(
            shape.text for slide in prs.slides for shape in slide.shapes if hasattr(shape, "text")
        )
        self.assertIn("Mars Colony", texts)
        self.assertIn("Landing pads", texts)

    def test_create_document_and_spreadsheet(self) -> None:
        import doc_builder

        doc = doc_builder.create_document_file(
            "Meeting Notes", ["First paragraph."], ["Action one"], out_dir=self.out
        )
        self.assertTrue(Path(doc["path"]).is_file())
        from docx import Document

        parsed = Document(doc["path"])
        text = "\n".join(p.text for p in parsed.paragraphs)
        self.assertIn("Meeting Notes", text)
        self.assertIn("Action one", text)

        sheet = doc_builder.create_spreadsheet(
            "Budget", [["Rent", 900], ["Food", 300]], headers=["Item", "Cost"], out_dir=self.out
        )
        self.assertTrue(Path(sheet["path"]).is_file())
        from openpyxl import load_workbook

        wb = load_workbook(sheet["path"])
        ws = wb.active
        self.assertEqual(ws["A1"].value, "Item")
        self.assertEqual(ws["A2"].value, "Rent")
        self.assertEqual(ws["B3"].value, 300)

    def test_create_from_brief_and_code(self) -> None:
        import doc_builder

        result = doc_builder.create_from_brief(
            "create a presentation about Mars. Water ice was found. Greenhouses can grow food.",
            out_dir=self.out,
        )
        self.assertEqual(result["kind"], "pptx")
        self.assertTrue(Path(result["path"]).is_file())

        code = doc_builder.create_from_brief(
            "create a python file called adder.py that adds two numbers",
            out_dir=self.out,
        )
        self.assertEqual(Path(code["path"]).name, "adder.py")
        self.assertIn("def main", Path(code["path"]).read_text(encoding="utf-8"))

    def test_path_traversal_stays_inside_out_dir(self) -> None:
        import doc_builder

        result = doc_builder.create_code_file("../../evil.py", "x = 1\n", out_dir=self.out)
        path = Path(result["path"]).resolve()
        self.assertEqual(path.parent, self.out.resolve())
        self.assertEqual(path.name, "evil.py")

    def test_dry_run_creates_nothing(self) -> None:
        import doc_builder

        result = doc_builder.create_from_brief(
            "create a presentation about Mars", out_dir=self.out, dry_run=True
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(list(self.out.iterdir()), [])


class GitWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.com"], capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Tester"], capture_output=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _commit(self, filename: str, content: str) -> None:
        (self.repo / filename).write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "init"], capture_output=True)

    def test_secret_scan_and_gitignore(self) -> None:
        (self.repo / ".env").write_text("API_TOKEN=supersecretvalue\n", encoding="utf-8")
        (self.repo / "app.py").write_text('KEY = "' + "AKIA" + "IOSFODNN7EXAMPLE" + '"\n', encoding="utf-8")
        (self.repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
        findings = git_workflow.find_secrets(self.repo)
        kinds = {f["kind"] for f in findings}
        paths = {f["path"] for f in findings}
        self.assertIn(".env", paths)
        self.assertTrue(kinds & {"secret-bearing filename", "aws access key", "hardcoded credential"})

        first = git_workflow.ensure_gitignore(self.repo)
        self.assertIn(".env", first["added"])
        second = git_workflow.ensure_gitignore(self.repo)
        self.assertEqual(second["added"], [])

    def test_push_blocked_by_secrets(self) -> None:
        self._commit("clean.py", "x = 1\n")
        (self.repo / ".env").write_text("TOKEN=abc123secret\n", encoding="utf-8")
        result = git_workflow.push_changes(self.repo, confirmed=True)
        self.assertFalse(result["ok"])
        self.assertIn("Blocked", result["message"])

    def test_create_repo_dry_run(self) -> None:
        base = Path(self._tmp.name) / "projects"
        result = git_workflow.create_repo("demo-repo", base_dir=base, dry_run=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["tier"], 2)
        self.assertIn("gh repo create demo-repo", " ".join(result["would_run"]))
        self.assertFalse((base / "demo-repo").exists())

    def test_push_dry_run(self) -> None:
        self._commit("clean.py", "x = 1\n")
        (self.repo / "new.py").write_text("y = 2\n", encoding="utf-8")
        result = git_workflow.push_changes(self.repo, dry_run=True)
        self.assertTrue(result["ok"], result)
        self.assertIn("Dry run", result["message"])
        self.assertTrue(any("push" in cmd for cmd in result["would_run"]))

    def test_run_checks_compile(self) -> None:
        (self.repo / "ok.py").write_text("value = 1\n", encoding="utf-8")
        good = git_workflow.run_checks(self.repo)
        self.assertTrue(good["ok"], good)
        (self.repo / "bad.py").write_text("def broken(:\n", encoding="utf-8")
        bad = git_workflow.run_checks(self.repo)
        self.assertFalse(bad["ok"])


class ScreenClickTests(unittest.TestCase):
    def _fake_capture(self, index=2, left=-1080, top=-480, w=400, h=300):
        import screen_click
        from PIL import Image

        return screen_click.MonitorCapture(
            index=index, left=left, top=top, width=w, height=h,
            image=Image.new("RGB", (w, h), (20, 20, 30)), primary=index == 1,
        )

    def test_coordinate_math_negative_offsets(self) -> None:
        import screen_click

        candidate = screen_click.Candidate(
            cid=1, monitor_index=2, x=-1080 + 100, y=-480 + 50, w=80, h=40, name="Settings"
        )
        self.assertEqual(candidate.center_global, (-1080 + 140, -480 + 70))

    def test_annotate_numbered_boxes(self) -> None:
        import screen_click

        with tempfile.TemporaryDirectory() as tmp:
            captures = [self._fake_capture(1, 0, 0), self._fake_capture(2)]
            candidates = [
                screen_click.Candidate(monitor_index=1, x=10, y=10, w=50, h=20, name="A"),
                screen_click.Candidate(monitor_index=2, x=-900, y=-300, w=60, h=24, name="B"),
            ]
            for i, cand in enumerate(candidates, start=1):
                cand.cid = i
            paths = screen_click.annotate_captures(captures, candidates, out_dir=tmp)
            self.assertEqual(set(paths), {1, 2})
            for path in paths.values():
                self.assertTrue(Path(path).is_file())

    def test_direct_resolve(self) -> None:
        import screen_click

        candidates = [
            screen_click.Candidate(cid=1, x=0, y=0, w=10, h=10, name="Cancel"),
            screen_click.Candidate(cid=2, x=20, y=0, w=10, h=10, name="Settings"),
            screen_click.Candidate(cid=3, x=40, y=0, w=10, h=10, name="Downloads"),
        ]
        found = screen_click.resolve_direct("settings button", candidates)
        self.assertIsNotNone(found)
        self.assertEqual(found.cid, 2)

    def test_core_query_and_fuzzy_deafen(self) -> None:
        import screen_click

        self.assertEqual(screen_click._core_query("defen button on discord"), "deafen")
        self.assertEqual(screen_click._core_query("death and button on discord"), "deafen")
        self.assertEqual(screen_click._core_query("settings button"), "settings")
        candidates = [
            screen_click.Candidate(cid=1, x=0, y=0, w=10, h=10, name="Mute"),
            screen_click.Candidate(cid=2, x=20, y=0, w=10, h=10, name="Deafen"),
            screen_click.Candidate(cid=3, x=40, y=0, w=10, h=10, name="Video"),
        ]
        found = screen_click.resolve_direct(
            screen_click._core_query("defen button on discord"), candidates
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.cid, 2)

    def test_ocr_merge_on_direct_miss(self) -> None:
        import screen_click

        clicks: list[tuple[int, int]] = []
        capture = self._fake_capture(index=1, left=0, top=0)
        uia_junk = screen_click.Candidate(
            cid=1, monitor_index=1, x=0, y=0, w=10, h=10, name="Unrelated"
        )
        ocr_hit = screen_click.Candidate(
            cid=0, monitor_index=1, x=120, y=90, w=90, h=24, name="Phase3ClickProbe", source="ocr"
        )
        with (
            patch.object(screen_click, "capture_monitors", lambda indices=None: [capture]),
            patch.object(screen_click, "collect_candidates", lambda caps, **k: [uia_junk]),
            patch.object(screen_click, "_ocr_candidates", lambda cap, **k: [ocr_hit]),
            patch.object(screen_click, "annotate_captures", lambda caps, cands, out_dir=None: {1: "fake.png"}),
            patch.object(screen_click, "_click_xy", lambda x, y: clicks.append((x, y))),
            patch.object(screen_click, "_window_at_point", lambda x, y: (0, 0)),
            patch.object(screen_click, "_set_foreground", lambda hwnd: None),
        ):
            result = screen_click.click_target("Phase3ClickProbe", in_game=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["method"], "ocr-direct")
        self.assertEqual(clicks, [(165, 102)])

    def test_click_target_dry_and_real_with_fakes(self) -> None:
        import screen_click

        clicks: list[tuple[int, int]] = []
        capture = self._fake_capture()
        candidate = screen_click.Candidate(
            cid=1, monitor_index=2, x=-900, y=-300, w=60, h=24, name="Settings"
        )
        with (
            patch.object(screen_click, "capture_monitors", lambda indices=None: [capture]),
            patch.object(screen_click, "collect_candidates", lambda caps, **k: [candidate]),
            patch.object(screen_click, "annotate_captures", lambda caps, cands, out_dir=None: {2: "fake.png"}),
            patch.object(screen_click, "_click_xy", lambda x, y: clicks.append((x, y))),
            patch.object(screen_click, "_window_at_point", lambda x, y: (0, 0)),
            patch.object(screen_click, "_set_foreground", lambda hwnd: None),
        ):
            dry = screen_click.click_target("Settings", dry_run=True, in_game=False)
            self.assertTrue(dry["ok"], dry)
            self.assertFalse(dry["clicked"])
            self.assertEqual((dry["global_x"], dry["global_y"]), (-870, -288))
            self.assertEqual(clicks, [])

            real = screen_click.click_target("Settings", in_game=False)
            self.assertTrue(real["ok"], real)
            self.assertTrue(real["clicked"])
            self.assertEqual(clicks, [(-870, -288)])

    def test_icon_candidates_from_contours(self) -> None:
        import screen_click
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (800, 400), (28, 28, 34))
        draw = ImageDraw.Draw(image)
        for x, y, w, h in [(40, 340, 44, 40), (120, 345, 44, 36), (210, 338, 50, 44)]:
            draw.rectangle([x, y, x + w, y + h], fill=(210, 210, 215))
        capture = screen_click.MonitorCapture(
            index=2, left=-1080, top=-480, width=800, height=400, image=image
        )
        found = screen_click._icon_candidates(capture, (-1080, -480, -280, -80))
        self.assertGreaterEqual(len(found), 2)
        centers = {(c.x + c.w // 2, c.y + c.h // 2) for c in found}
        self.assertTrue(
            any(abs(cx - (-1080 + 62)) < 20 and abs(cy - (-480 + 360)) < 20 for cx, cy in centers),
            centers,
        )

    def test_vision_crop_pick(self) -> None:
        import screen_click
        from PIL import Image

        capture = screen_click.MonitorCapture(
            index=2, left=-1080, top=-480, width=800, height=400,
            image=Image.new("RGB", (800, 400), (28, 28, 34)),
        )
        icons = [
            screen_click.Candidate(cid=11, monitor_index=2, x=-1040, y=-140, w=40, h=40, source="icon"),
            screen_click.Candidate(cid=12, monitor_index=2, x=-960, y=-140, w=40, h=40, source="icon"),
        ]
        with patch.object(screen_click, "_vision_query", return_value="12") as mock_query:
            picked = screen_click._resolve_vision_crop(
                capture, (-1080, -480, -280, -80), icons, "deafen button", model="qwen2.5vl:7b"
            )
        self.assertIsNotNone(picked)
        self.assertEqual(picked.cid, 12)
        self.assertTrue(mock_query.called)

    def test_vision_hallucination_guard(self) -> None:
        import screen_click

        capture = self._fake_capture(index=1, left=0, top=0)
        junk = screen_click.Candidate(
            cid=7, monitor_index=1, x=0, y=0, w=191, h=20,
            name="now covers the point.", source="ocr",
        )
        clicks: list[tuple[int, int]] = []
        with (
            patch.object(screen_click, "capture_monitors", lambda indices=None: [capture]),
            patch.object(screen_click, "collect_candidates", lambda caps, **k: [junk]),
            patch.object(screen_click, "_ocr_candidates", lambda cap, **k: []),
            patch.object(screen_click, "_find_hint_window", lambda caps, hint: None),
            patch.object(screen_click, "annotate_captures", lambda caps, cands, out_dir=None: {1: "fake.png"}),
            patch.object(screen_click, "_gpu_free_mb", lambda: 9000),
            patch.object(screen_click, "ensure_vision_model", lambda allow_pull=True: {"ok": True, "model": "qwen2.5vl:7b"}),
            patch.object(screen_click, "resolve_vision", return_value=(junk, "qwen2.5vl:7b")),
            patch.object(screen_click, "_click_xy", lambda x, y: clicks.append((x, y))),
            patch.object(screen_click, "_window_at_point", lambda x, y: (0, 0)),
            patch.object(screen_click, "_set_foreground", lambda hwnd: None),
        ):
            result = screen_click.click_target(
                "death and button on discord", dry_run=True, in_game=False, use_vision=True
            )
        self.assertFalse(result["ok"])
        self.assertFalse(result["clicked"])
        self.assertEqual(clicks, [])
        self.assertIn("vision_rejected", result)

    def test_vision_unloads_other_models_before_refusing(self) -> None:
        import context_guard
        import screen_click

        capture = self._fake_capture(index=1, left=0, top=0)
        hit = screen_click.Candidate(
            cid=1, monitor_index=1, x=10, y=10, w=40, h=24, name="Deafen", source="uia"
        )
        unloads: list = []
        with (
            patch.object(screen_click, "capture_monitors", lambda indices=None: [capture]),
            patch.object(screen_click, "collect_candidates", lambda caps, **k: []),
            patch.object(screen_click, "_ocr_candidates", lambda cap, **k: []),
            patch.object(screen_click, "_find_hint_window", lambda caps, hint: None),
            patch.object(screen_click, "annotate_captures", lambda caps, cands, out_dir=None: {1: "fake.png"}),
            patch.object(screen_click, "_gpu_free_mb", side_effect=[1000, 9000]),
            patch.object(context_guard, "unload_idle_models", lambda keep_model=None: unloads.append(keep_model) or []),
            patch.object(screen_click, "ensure_vision_model", lambda allow_pull=True: {"ok": True, "model": "qwen2.5vl:7b"}),
            patch.object(screen_click, "resolve_vision", return_value=(hit, "qwen2.5vl:7b")),
            patch.object(screen_click, "_window_at_point", lambda x, y: (0, 0)),
            patch.object(screen_click, "_set_foreground", lambda hwnd: None),
            patch.object(screen_click, "_click_xy", lambda x, y: None),
        ):
            result = screen_click.click_target(
                "deafen button on discord", dry_run=True, in_game=False, use_vision=True
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(unloads, ["qwen3.5:2b"])

    def test_click_target_blocks_in_game(self) -> None:
        import screen_click

        def boom(indices=None):
            raise AssertionError("must not capture while blocked")

        with patch.object(screen_click, "capture_monitors", boom):
            result = screen_click.click_target("Settings", in_game=True)
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("blocked"))
        self.assertEqual(result["message"], "Blocked.")

    def test_destructive_click_requires_tier3(self) -> None:
        import screen_click

        clicks: list[tuple[int, int]] = []
        capture = self._fake_capture(index=1, left=0, top=0)
        candidate = screen_click.Candidate(
            cid=1, monitor_index=1, x=100, y=100, w=80, h=30, name="Delete"
        )
        answers = iter([True, True])
        with (
            patch.object(screen_click, "capture_monitors", lambda indices=None: [capture]),
            patch.object(screen_click, "collect_candidates", lambda caps, **k: [candidate]),
            patch.object(screen_click, "annotate_captures", lambda caps, cands, out_dir=None: {1: "fake.png"}),
            patch.object(screen_click, "_click_xy", lambda x, y: clicks.append((x, y))),
            patch.object(screen_click, "_window_at_point", lambda x, y: (0, 0)),
            patch.object(screen_click, "_set_foreground", lambda hwnd: None),
        ):
            dry = screen_click.click_target("Delete", dry_run=True, in_game=False)
            self.assertEqual(dry["tier"], 3)
            self.assertIn("Tier 3", dry["message"])
            self.assertEqual(clicks, [])

            refused = screen_click.click_target("Delete", in_game=False)
            self.assertFalse(refused["ok"])
            self.assertTrue(refused.get("needs_confirmation"))

            approved = screen_click.click_target(
                "Delete", in_game=False, confirm=lambda prompt: next(answers)
            )
            self.assertTrue(approved["ok"], approved)
            self.assertEqual(clicks, [(140, 115)])

    def test_vision_resolve_and_unload(self) -> None:
        import screen_click

        calls: list[str] = []

        class FakeResponse:
            def __init__(self, payload: dict):
                self._payload = payload

            def read(self) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            calls.append(url)
            if url.endswith("/api/chat"):
                return FakeResponse({"message": {"content": "2"}})
            return FakeResponse({"response": ""})

        capture = self._fake_capture(index=1, left=0, top=0)
        candidates = [
            screen_click.Candidate(cid=1, monitor_index=1, x=0, y=0, w=10, h=10, name="A"),
            screen_click.Candidate(cid=2, monitor_index=1, x=20, y=0, w=10, h=10, name="B"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            annotated = screen_click.annotate_captures([capture], candidates, out_dir=tmp)
            with patch("urllib.request.urlopen", fake_urlopen):
                found, model = screen_click.resolve_vision(
                    "button B", [capture], candidates, annotated, model="qwen2.5vl:7b"
                )
        self.assertIsNotNone(found)
        self.assertEqual(found.cid, 2)
        self.assertEqual(model, "qwen2.5vl:7b")
        api_calls = [c for c in calls if "/api/" in c]
        self.assertEqual(len(api_calls), 2)  # direct chat + unload generate (router tried first)
        self.assertTrue(api_calls[1].endswith("/api/generate"))

    def test_real_capture_smoke(self) -> None:
        import screen_click

        try:
            monitors = screen_click.list_monitors()
            captures = screen_click.capture_monitors([1])
        except Exception as exc:
            self.skipTest(f"display capture unavailable: {exc}")
        self.assertGreaterEqual(len(monitors), 1)
        self.assertEqual(captures[0].image.size, (monitors[0]["width"], monitors[0]["height"]))
        candidates = screen_click._uia_candidates(captures[0])
        self.assertIsInstance(candidates, list)


class AutomatorAndRouterPhase3Tests(unittest.TestCase):
    def test_parse_phase3_steps_and_tiers(self) -> None:
        steps = task_automator.parse_steps("create a presentation about Mars")
        self.assertEqual(steps[0]["type"], "create_document")
        self.assertEqual(permissions.step_tier(steps[0]), 1)

        steps = task_automator.parse_steps("click the Settings button")
        self.assertEqual(steps[0]["type"], "screen_click")
        self.assertEqual(steps[0]["target"], "settings button")
        self.assertEqual(permissions.step_tier(steps[0]), 2)

        steps = task_automator.parse_steps("click the Delete button")
        self.assertEqual(permissions.step_tier(steps[0]), 3)

        steps = task_automator.parse_steps("create a github repo called demo")
        self.assertEqual(steps[0]["type"], "git_action")
        self.assertEqual(steps[0]["action"], "create_repo")

        task = {"name": "T", "steps": [{"type": "screen_click", "target": "Settings"}]}
        self.assertEqual(task_automator.game_mode_policy(task["steps"]), "defer")

    def test_execute_create_document_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = {
                "name": "Deck",
                "permission_tier": 1,
                "game_mode_policy": "allow_silent",
                "steps": [
                    {
                        "type": "create_document",
                        "brief": "create a presentation about Mars. Water found. Food grows.",
                        "out_dir": tmp,
                    }
                ],
            }
            result = task_automator.execute_task(task)
            self.assertTrue(result["ok"], result)
            self.assertTrue(list(Path(tmp).glob("*.pptx")))

    def test_router_intents(self) -> None:
        intent, values = fast_actions.match_intent("create a presentation about Mars")
        self.assertEqual(intent, "create_document")
        intent, values = fast_actions.match_intent("click the Settings button")
        self.assertEqual(intent, "screen_click")
        self.assertEqual(values["target"], "settings button")
        intent, values = fast_actions.match_intent("create a github repo called demo")
        self.assertEqual(intent, "gh_repo_create")
        self.assertEqual(values["name"], "demo")
        intent, _ = fast_actions.match_intent("push to github")
        self.assertEqual(intent, "git_push")

    def test_router_create_document_dry_and_screen_blocked(self) -> None:
        result = fast_actions.handle("create a presentation about Mars", dry_run=True)
        self.assertEqual(result.action, "create_document")
        self.assertTrue(result.ok)
        self.assertIn("Dry run", result.response)

        blocked = fast_actions.handle("click the Settings button", in_game=True)
        self.assertEqual(blocked.action, "screen_click")
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.response, "Blocked.")

    def test_router_screen_click_vision_by_default(self) -> None:
        import screen_click

        seen: dict = {}

        def fake_click_target(target, **kwargs):
            seen.update(kwargs)
            return {
                "ok": True, "message": "Clicked X.", "tier": 1, "method": "direct",
                "candidate": {"id": 1, "name": "X"}, "global_x": 5, "global_y": 6,
                "vision_model": None,
            }

        old = os.environ.pop("JARVIS_SCREEN_VISION", None)
        try:
            with patch.object(screen_click, "click_target", fake_click_target):
                result = fast_actions.handle("click the X button", in_game=False)
        finally:
            if old is not None:
                os.environ["JARVIS_SCREEN_VISION"] = old
        self.assertTrue(result.ok, result.response)
        self.assertTrue(seen.get("use_vision"))

    def test_router_gh_create_dry_run(self) -> None:
        result = fast_actions.handle("create a github repo called demo", dry_run=True)
        self.assertEqual(result.action, "gh_repo_create")
        self.assertTrue(result.ok, result.response)
        self.assertEqual(result.details.get("tier"), 2)
        self.assertIn("Dry run", result.response)


class Phase3ToolAndOptimizerTests(unittest.TestCase):
    def test_create_document_tool(self) -> None:
        import openjarvis.tools  # noqa: F401
        from openjarvis.core.registry import ToolRegistry
        from openjarvis.tools.create_document import CreateDocumentTool

        self.assertTrue(ToolRegistry.contains("create_document"))
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("JARVIS_WORKSPACE")
            os.environ["JARVIS_WORKSPACE"] = tmp
            try:
                tool = CreateDocumentTool()
                result = tool.execute(
                    kind="docx", title="Tool Doc", content="Hello from the tool."
                )
                self.assertTrue(result.success, result.content)
                self.assertTrue(list(Path(tmp).glob("*.docx")))
            finally:
                if old is None:
                    os.environ.pop("JARVIS_WORKSPACE", None)
                else:
                    os.environ["JARVIS_WORKSPACE"] = old

    def test_screen_click_tool_registered_and_refuses_empty(self) -> None:
        import openjarvis.tools  # noqa: F401
        from openjarvis.core.registry import ToolRegistry
        from openjarvis.tools.screen_click import ScreenClickTool

        self.assertTrue(ToolRegistry.contains("screen_click"))
        tool = ScreenClickTool()
        result = tool.execute()
        self.assertFalse(result.success)
        self.assertIn("Which on-screen target", result.content)
        # Regression: loading the workspace module must register it in
        # sys.modules first (its dataclasses look the module up there).
        from openjarvis.tools.screen_click import _load_workspace_module

        module = _load_workspace_module("screen_click")
        self.assertTrue(hasattr(module, "click_target"))

    def test_optimizer_phase3_check(self) -> None:
        import optimizer

        report = optimizer.apply(apply_env=False, write_config=False)
        phase3 = report["phase3"]
        self.assertTrue(phase3["packages_ok"], phase3)
        self.assertGreaterEqual(phase3.get("monitor_count") or 0, 1)
        self.assertTrue(all(phase3["tools_enabled"].values()), phase3)


if __name__ == "__main__":
    unittest.main(verbosity=2)

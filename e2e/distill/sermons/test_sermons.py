import contextlib
import csv
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from catalog import FIELDS, catalog, sha
from pipeline import consume, initialize, key, total, unpack
from verify import verify


class TestModels:
    """Fixture only. No production selector for this class."""

    fail = False

    def translate(self, english):
        if self.fail:
            raise RuntimeError("interrupted")
        return "Estas son las palabras de la prueba.", "Es una prueba."

    def render(self, d, english, texts, seed):
        assert not (d / "synthetic.wav").exists()
        for name, text, voice in zip(
            ("synthetic", "full", "concise"), (english, *texts), ("en-us", "es", "es")
        ):
            subprocess.run(
                ["espeak", "-v", voice, "-w", d / (name + ".wav"), text], check=True
            )


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "ECC"
        self.root.mkdir()
        self.rows = []
        for i, part in enumerate(("train0", "train1", "holdout")):
            p = self.root / f"{i}.wav"
            subprocess.run(
                [
                    "espeak",
                    "-v",
                    "en-us",
                    "-w",
                    p,
                    "This is a fairly long example number " + str(i),
                ],
                check=True,
            )
            self.rows.append(
                {
                    "path": p.name,
                    "sha256": sha(p),
                    "speaker": "a" if i < 2 else "b",
                    "sermon": str(i),
                    "partition": part,
                }
            )
        self.manifest = self.base / "review.tsv"
        self.save()

    def save(self):
        with self.manifest.open("w") as f:
            w = csv.DictWriter(f, FIELDS, delimiter="\t")
            w.writeheader()
            w.writerows(self.rows)

    def test_protected(self):
        self.assertEqual(len(catalog(self.root, self.manifest)), 3)
        for field in ("speaker", "sermon", "sha256"):
            with self.subTest(field=field):
                self.rows[2][field], old = self.rows[0][field], self.rows[2][field]
                self.save()
                with self.assertRaises(ValueError):
                    catalog(self.root, self.manifest)
                self.rows[2][field] = old
        self.rows.pop()
        self.save()
        with self.assertRaises(ValueError):
            catalog(self.root, self.manifest)

    def test_transaction_resume_verify(self):
        def block(text):
            return {
                "start": 0,
                "next": 60000,
                "english_probability": 0.99,
                "segments": [
                    {"start_ms": 0, "end_ms": 1600, "english": x} for x in text
                ],
            }

        m = TestModels()
        shared = "Here are some unique words."
        other = "Another line for shard two."
        cfg = {"manifest": sha(self.manifest), "keep": False, "target_ms": 1}
        with contextlib.closing(sqlite3.connect(self.base / "db")) as db:
            initialize(db, cfg)
            m.fail = True
            with self.assertRaises(RuntimeError):
                consume(
                    db,
                    self.root,
                    self.rows[0],
                    [block([shared])],
                    m,
                    self.base,
                    1,
                    False,
                )
            self.assertFalse(db.execute("SELECT * FROM cursor").fetchall())
            m.fail = False
            for i, lines in enumerate(([shared], [shared.upper(), other])):
                consume(
                    db, self.root, self.rows[i], [block(lines)], m, self.base, 1, False
                )
            initialize(db, cfg)
            with self.assertRaises(ValueError):
                initialize(db, dict(cfg, keep=True))
            totals = verify(db, self.manifest, self.root, 1)
            self.assertEqual(totals["train1"], total(db, "train1"))
            self.assertEqual(db.execute("SELECT count(*) FROM pair").fetchone(), (2,))
            meta, source = db.execute(
                "SELECT receipt,source FROM pair WHERE id=?", (key(other),)
            ).fetchone()
            self.assertIsNone(source)
            self.assertEqual(unpack(meta)["recording"], self.rows[1])
            db.execute("UPDATE pair SET full=x'00' WHERE shard='train0'")
            with self.assertRaisesRegex(ValueError, "hash"):
                verify(db, self.manifest, self.root, 1)

    def test_qc_and_optional_original(self):
        block = {
            "next": 60000,
            "english_probability": 0.95,
            "segments": [
                {
                    "start_ms": 100000,
                    "end_ms": 101600,
                    "english": "No source audio is here.",
                },
                {
                    "start_ms": 0,
                    "end_ms": 1600,
                    "english": "Keep this original as input.",
                },
            ],
        }
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            initialize(db, {})
            consume(
                db,
                self.root,
                self.rows[0],
                [block],
                TestModels(),
                self.base,
                60000,
                True,
            )
            self.assertEqual(
                db.execute("SELECT * FROM rejected").fetchall(), [("short-source", 1)]
            )
            source, prompt = db.execute("SELECT source, synthetic FROM pair").fetchone()
            self.assertNotEqual(source, prompt)
            self.assertEqual(db.execute("SELECT next_ms FROM cursor").fetchone(), (-1,))

    def test_render_only(self):
        here = Path(__file__).resolve().parent
        env = dict(os.environ, ECC_ROOT=str(self.root), NOMAD_ADDR="http://127.0.0.1:1")
        hashes = []
        for n in ("a", "b"):
            stage = self.base / n
            subprocess.run(
                ["bash", here / "job.sh", self.manifest, stage], check=True, env=env
            )
            hashes.append(sha(stage / "src.tgz"))
            job = json.loads((stage / "job.json").read_bytes())["Job"]
            task = job["TaskGroups"][0]["Tasks"][0]
            self.assertEqual(task["Env"]["SERMON_BUNDLE_SHA"], hashes[-1])
            self.assertEqual(job["ID"], "qol-ecc-sermons")
            self.assertIn(
                "/mnt/moosefs/media/audiobooks/ECC:/ecc:ro", task["Config"]["volumes"]
            )
        self.assertEqual(*hashes)


if __name__ == "__main__":
    unittest.main()

import json
import os
from pathlib import Path
from types import SimpleNamespace as Obj
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api import app
import api_v1 as v


class API(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.multiple(v, jobs=root/"jobs", token_file=root/"token"))
        self.enterContext(patch.dict(os.environ, PRIVATE_API="1", ENABLE_JOBS="0"))
        v.token_file.write_text("x"*32)
        self.client = app.test_client()
        self.auth = {"Authorization": "Bearer " + "x"*32}
        self.batch = dict(job="test-1", items=[dict(id="42", name="A")])

    def post(self):
        return self.client.post("/v1/run", json=self.batch, headers=self.auth)

    def get(self, path):
        return self.client.get("/v1/" + path, headers=self.auth)

    def test_access(self):
        self.assertEqual(self.client.get("/v1/catalog").status_code, 401)
        self.assertEqual(self.client.post("/run").status_code, 403)
        self.assertEqual(self.post().status_code, 403)
        v.token_file.unlink()
        self.assertEqual(self.get("catalog").status_code, 503)

    @patch("subprocess.check_output", return_value="prefix\n42 51 42\n")
    def test_catalog(self, cmd):
        self.assertEqual(self.get("catalog").json["ids"], ["42","51"])
        self.assertEqual(self.get("catalog?language=bad").status_code, 400)
        cmd.return_value = "invalid"
        self.assertEqual(self.get("catalog").status_code, 502)

    @patch("api_v1.details")
    def test_details(self, lookup):
        lookup.return_value = (None, Obj(title=Obj(language=4,name="A",author="B"),
                                         chapters=[Obj(chapter_id=3,name="C",sub_title="D")]))
        self.assertEqual(self.get("title/42").json["language"], "pt-BR")
        self.assertEqual(self.get("title/42/chapters").json["chapters"][0]["id"], "3")
        self.assertEqual(self.get("title/bad").status_code, 400)

    def test_paths(self):
        os.environ["ENABLE_JOBS"]="1"
        for name in ["../foo", ".", "..", "x/y", "a\\b", "a\n"]:
            self.batch["items"][0]["name"] = name
            self.assertEqual(self.post().status_code, 400)
        self.assertFalse(v.valid([dict(id="1",name="a"),dict(id="2",name="A")]))

    @patch("threading.Thread")
    def test_repeat(self, thread):
        os.environ["ENABLE_JOBS"]="1"
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.post().status_code, 200)
        self.batch["items"][0]["name"]="B"
        self.assertEqual(self.post().status_code, 409)
        self.batch["job"]="other"
        self.assertEqual(self.post().status_code, 409)
        thread.return_value.start.assert_called_once()

    @patch("subprocess.run")
    @patch("threading.Thread")
    def test_completion(self, thread, run):
        os.environ["ENABLE_JOBS"]="1"
        self.post()
        data = dict(results=[{}],failed=0,partial=0,failed_chapters=0,no_file=0,downloaded=2)
        run.return_value = Obj(stdout="MANGAPLUS_RESULT="+json.dumps(data)+"\n",returncode=0)
        v.execute("test-1", self.batch["items"])
        self.assertEqual(self.get("status/test-1").json["result"]["downloaded"], 2)
        self.assertEqual(self.post().json["state"], "done")
        self.batch["job"]="test-2"
        self.assertEqual(self.post().status_code, 202)
        run.return_value = Obj(stdout="incomplete",returncode=1)
        v.execute("test-2", self.batch["items"])
        self.assertEqual(self.get("status/test-2").json["state"], "uncertain")
        self.batch["job"]="test-3"
        self.assertEqual(self.post().status_code, 409)

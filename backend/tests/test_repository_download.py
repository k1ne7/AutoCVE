import asyncio
from contextlib import contextmanager, asynccontextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
import zipfile

import httpx
from app.services.repository_download import RepositoryDownloader, DownloadError, PermanentDownloadError

COMMIT="a"*40
TREE="b"*40

def blob(data):
    return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()

class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory=tempfile.TemporaryDirectory(dir=".")
        self.root=Path(self.directory.name).resolve()
        self.messages=[]
    async def asyncTearDown(self):
        self.directory.cleanup()

    def downloader(self, **kwargs):
        async def emit(message):
            self.messages.append(message)
        return RepositoryDownloader(self.root/"cache",owner="one",emit=emit,**kwargs)

    def archive_fixture(self, entries=None, **options):
        files=entries or {"README":b"hello\n","src/app.py":b"print('hello')\n"}
        zipped=io.BytesIO()
        with zipfile.ZipFile(zipped,"w") as archive:
            for name,data in files.items():
                archive.writestr("repo-"+COMMIT+"/"+name,data)
        tree={"truncated":False,"tree":[{"path":name,"type":"blob","mode":"100644","size":len(data),"sha":blob(data)}
                                       for name,data in files.items()]}
        tree.update(options)
        return zipped.getvalue(),tree

    @contextmanager
    def fixture_client(self, zipped, tree, statuses=None):
        original=httpx.AsyncClient
        requests=[]
        async def handle(request):
            requests.append(request)
            if "/commits/" in request.url.path:
                return httpx.Response(200,json={"sha":COMMIT,"commit":{"tree":{"sha":TREE}}})
            if "/git/trees/" in request.url.path:
                return httpx.Response(200,json=tree)
            return httpx.Response(200,content=zipped)
        transport=httpx.MockTransport(handle)
        def client(*args,**kwargs):
            kwargs.pop("proxy",None)
            return original(*args,transport=transport,**kwargs)
        with patch("app.services.repository_download.httpx.AsyncClient",side_effect=client):
            yield requests

    async def test_archive_fallback_is_pinned_complete_and_cached(self):
        zipped,tree=self.archive_fixture()
        downloader=self.downloader(attempts=1)
        downloader.git_download=AsyncMock(side_effect=DownloadError("TLS EOF"))
        target=self.root/"workspace/repo"
        with self.fixture_client(zipped,tree) as requests:
            await downloader.prepare("https://github.com/o/r","main",target)
            self.assertTrue((target/"src/app.py").is_file())
            self.assertEqual(json.loads((target.parent/".source-receipt.json").read_text())["commit"],COMMIT)
            archive_requests=[r for r in requests if r.url.host=="codeload.github.com"]
            self.assertEqual(archive_requests[0].url.path,"/o/r/zip/"+COMMIT)
            (target/"README").write_text("workspace changed")
            second=self.downloader(attempts=1)
            second.git_download=AsyncMock(side_effect=AssertionError("cache was not reused"))
            await second.prepare("https://github.com/o/r","main",self.root/"other/repo")
            self.assertEqual((self.root/"other/repo/README").read_bytes(),b"hello\n")
            cache=next(p for p in (self.root/"cache").iterdir() if not p.name.startswith("."))
            (cache/"repo/README").write_text("corrupt")
            third=self.downloader(attempts=1)
            third.git_download=AsyncMock(side_effect=DownloadError("EOF"))
            await third.prepare("https://github.com/o/r","main",self.root/"third/repo")
            self.assertEqual(third.git_download.await_count,1)

    async def test_archive_rejects_missing_files_and_preserves_old_workspace(self):
        zipped,tree=self.archive_fixture()
        tree["tree"].append({"path":"missing.py","type":"blob","mode":"100644","sha":blob(b"x")})
        target=self.root/"workspace/repo"
        target.mkdir(parents=True)
        (target/"keep").write_text("old")
        downloader=self.downloader(attempts=1)
        downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        with self.fixture_client(zipped,tree):
            with self.assertRaises(DownloadError):
                await downloader.prepare("https://github.com/o/r","main",target)
        self.assertEqual((target/"keep").read_text(),"old")
        self.assertFalse(list((self.root/"cache").glob(".partial-*")))

    async def test_submodule_archive_is_not_silently_used(self):
        zipped,tree=self.archive_fixture()
        tree["tree"].append({"path":"sub","type":"commit","mode":"160000","sha":"c"*40})
        downloader=self.downloader(attempts=1)
        downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        with self.fixture_client(zipped,tree):
            with self.assertRaisesRegex(DownloadError,"子模块"):
                await downloader.prepare("https://github.com/o/r","main",self.root/"repo")

    async def test_retry_does_not_retry_permission_failures(self):
        downloader=self.downloader(attempts=3)
        downloader.url="https://github.com/o/r"
        downloader.commit=COMMIT
        work=self.root/"work"
        work.mkdir()
        calls=0
        async def run(args,**kwargs):
            nonlocal calls
            if "fetch" in args:
                calls+=1
                if calls==1:
                    raise DownloadError("early EOF")
            return COMMIT if "rev-parse" in args else ""
        downloader.run_git=AsyncMock(side_effect=run)
        downloader.pause=AsyncMock()
        await downloader.git_download(work)
        self.assertEqual(calls,2)
        work=self.root/"work2"
        work.mkdir()
        async def fail(args,**kwargs):
            if "fetch" in args:raise PermanentDownloadError("authentication failed")
            return ""
        downloader.run_git=AsyncMock(side_effect=fail)
        with self.assertRaises(PermanentDownloadError):
            await downloader.git_download(work)
        self.assertEqual(sum("fetch" in c.args[0] for c in downloader.run_git.await_args_list),1)

    async def test_symlink_and_archive_content_validation(self):
        zipped,tree=self.archive_fixture({"link":b"README","README":b"ok"})
        tree["tree"][0]["mode"]="120000"
        downloader=self.downloader(attempts=1)
        downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        with self.fixture_client(zipped,tree):
            await downloader.prepare("https://github.com/o/r","main",self.root/"repo")
        self.assertTrue((self.root/"repo/link").is_symlink())
        self.assertEqual((self.root/"repo/link").read_bytes(),b"ok")
        tree["tree"][1]["sha"]="0"*40
        bad=self.downloader(attempts=1)
        bad.owner="different"
        bad.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        with self.fixture_client(zipped,tree):
            with self.assertRaisesRegex(DownloadError,"对象"):
                await bad.prepare("https://github.com/o/r","main",self.root/"bad/repo")

    async def test_cancelled_batch_stops_download_before_publication(self):
        downloader=self.downloader(attempts=1)
        downloader.pin=AsyncMock(return_value=COMMIT)
        async def wait(_):
            await asyncio.sleep(60)
        downloader.git_download=AsyncMock(side_effect=wait)
        class BatchCancelled(Exception):pass
        async def poll():raise BatchCancelled()
        downloader.poll=poll
        with self.assertRaises(BatchCancelled):
            await downloader.prepare("https://github.com/o/r","main",self.root/"repo")
        self.assertFalse((self.root/"repo").exists())

    async def test_process_timeout_and_secret_redaction(self):
        script=self.root/"git"
        script.write_text("#!/bin/sh\nsleep 30 &\nwait\n")
        script.chmod(0o755)
        downloader=self.downloader(idle_timeout=0.2)
        downloader.url="https://github.com/o/r"
        with patch.dict(os.environ,{"PATH":str(self.root)+os.pathsep+os.environ["PATH"]}):
            with self.assertRaisesRegex(DownloadError,"无传输"):
                await downloader.run_git(["fetch"],timeout=2)
        downloader._secrets=["private-token"]
        self.assertNotIn("private-token",downloader.redact("https://oauth2:private-token@github.com/o/r"))

    async def test_range_retry_handles_both_206_and_ignored_range(self):
        for supports_range in (False, True):
            data=os.urandom(600000)
            zipped,tree=self.archive_fixture({"large.bin":data})
            original=httpx.AsyncClient
            calls=[]
            class Broken(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield zipped[:262144]
                    raise httpx.ReadError("connection reset")
            async def handle(request):
                if "/commits/" in request.url.path:
                    return httpx.Response(200,json={"sha":COMMIT,"commit":{"tree":{"sha":TREE}}})
                if "/git/trees/" in request.url.path:
                    return httpx.Response(200,json=tree)
                calls.append(request)
                if len(calls)==1:
                    return httpx.Response(200,headers={"ETag": '"fixed-object"'},stream=Broken())
                offset=int(request.headers["Range"].removeprefix("bytes=").removesuffix("-"))
                if supports_range:
                    return httpx.Response(206,headers={"Content-Range":f"bytes {offset}-{len(zipped)-1}/{len(zipped)}"},
                                          content=zipped[offset:])
                return httpx.Response(200,content=zipped)
            transport=httpx.MockTransport(handle)
            def client(*args,**kwargs):
                kwargs.pop("proxy",None)
                return original(*args,transport=transport,**kwargs)
            downloader=self.downloader(attempts=2)
            downloader.owner=str(supports_range)
            downloader.pause=AsyncMock()
            downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
            with patch("app.services.repository_download.httpx.AsyncClient",side_effect=client):
                await downloader.prepare("https://github.com/o/r","main",self.root/str(supports_range)/"repo")
            self.assertEqual((self.root/str(supports_range)/"repo/large.bin").read_bytes(),data)
            self.assertEqual(len(calls),2)

    async def test_zip_slip_and_lfs_are_rejected(self):
        for files in ({"../../escape":b"bad"},{".gitattributes":b"*.bin filter=lfs diff=lfs"}):
            zipped,tree=self.archive_fixture(files)
            downloader=self.downloader(attempts=1)
            downloader.owner=next(iter(files))
            downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
            with self.fixture_client(zipped,tree):
                with self.assertRaises(DownloadError):
                    await downloader.prepare("https://github.com/o/r","main",self.root/"bad/repo")
            self.assertFalse((self.root/"escape").exists())

    async def test_concurrent_imports_share_one_complete_cache(self):
        zipped,tree=self.archive_fixture()
        first=self.downloader(attempts=1)
        second=self.downloader(attempts=1)
        first.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        second.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        with self.fixture_client(zipped,tree):
            await asyncio.gather(
                first.prepare("https://github.com/o/r","main",self.root/"first/repo"),
                second.prepare("https://github.com/o/r","main",self.root/"second/repo"),
            )
        self.assertEqual(first.git_download.await_count+second.git_download.await_count,1)

    async def test_atomic_swap_failure_keeps_previous_workspace(self):
        zipped,tree=self.archive_fixture()
        target=self.root/"workspace/repo"
        target.mkdir(parents=True)
        (target/"keep").write_text("previous")
        downloader=self.downloader(attempts=1)
        downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
        real_replace=os.replace
        def fail_publish(src,dst):
            if Path(src).name.startswith(".checkout-"):
                raise OSError("simulated rename failure")
            return real_replace(src,dst)
        with self.fixture_client(zipped,tree),patch("app.services.repository_download.os.replace",side_effect=fail_publish):
            with self.assertRaises(OSError):
                await downloader.prepare("https://github.com/o/r","main",target)
        self.assertEqual((target/"keep").read_text(),"previous")

    async def test_receipt_cannot_validate_a_different_incomplete_directory(self):
        target=self.root/"workspace/repo"
        target.mkdir(parents=True)
        (target.parent/".source-receipt.json").write_text(json.dumps(
            {"url":"https://github.com/o/r","complete":True,"directory_identity":[-1,-1]}))
        downloader=self.downloader()
        self.assertFalse(await downloader.workspace_ready("https://github.com/o/r",target))

    async def test_import_progress_and_database_cancellation(self):
        from app.services.one_click_cve import runner
        from app.models.one_click_cve import OneClickCveBatchStatus
        db=SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda:None)),
            add=MagicMock(),flush=AsyncMock(),commit=AsyncMock(),refresh=AsyncMock(),rollback=AsyncMock())
        batch=SimpleNamespace(status=OneClickCveBatchStatus.RUNNING,current_step="")
        progress_db=SimpleNamespace(get=AsyncMock(return_value=batch),commit=AsyncMock())
        @asynccontextmanager
        async def session():
            yield progress_db
        async def prepare(**kwargs):
            await kwargs["event_emitter"].emit_info("progress "*100)
            self.assertLessEqual(len(batch.current_step),250)
            batch.status=OneClickCveBatchStatus.CANCELLED
            await kwargs["download_poll"]()
        candidate=SimpleNamespace(full_name="o/r",repository_url="https://github.com/o/r",
                                  description="",language="Python",default_branch="main")
        with patch.object(runner,"async_session_factory",session),patch(
            "app.api.v1.endpoints.projects._prepare_project_workspace",side_effect=prepare
        ):
            with self.assertRaises(runner.OneClickCveBatchCancelled):
                await runner._get_or_create_project(db,"owner",candidate,batch_id="batch")
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    async def test_cache_scope_does_not_share_private_sources_between_users(self):
        zipped,tree=self.archive_fixture()
        with self.fixture_client(zipped,tree):
            for owner in ("one","two"):
                downloader=self.downloader(attempts=1)
                downloader.owner=owner
                downloader.git_download=AsyncMock(side_effect=DownloadError("EOF"))
                await downloader.prepare("https://github.com/o/r","main",self.root/owner/"repo")
        entries=[p for p in (self.root/"cache").iterdir() if not p.name.startswith(".")]
        self.assertEqual(len(entries),2)

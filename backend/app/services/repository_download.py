"""Reliable, version-pinned repository acquisition. Never publishes partial downloads."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import threading
import time
from urllib.parse import quote, unquote, urlsplit, urlunsplit
import uuid
import zipfile

import httpx
from .github_network import github_git_environment, github_http_options

SHA = re.compile(r"^[0-9a-fA-F]{40}$")


class DownloadError(RuntimeError):
    pass


class PermanentDownloadError(DownloadError):
    pass


def safe_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PermanentDownloadError("仓库地址必须是 HTTP 或 HTTPS")
    host = parsed.hostname.lower()
    netloc = host + ((":" + str(parsed.port)) if parsed.port else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))


async def disk_work(function):
    stopped = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(function, stopped))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        with contextlib.suppress(BaseException):
            await worker
        raise


def inventory(root: Path, stopped, *, exclude_git=True):
    result = {}
    for directory, directories, files in os.walk(root, followlinks=False):
        if exclude_git and Path(directory) == root:
            directories[:] = [name for name in directories if name != ".git"]
        for name in list(directories):
            path = Path(directory) / name
            if path.is_symlink():
                files.append(name)
                directories.remove(name)
        for name in files:
            if stopped.is_set():
                raise InterruptedError("下载已取消")
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                result[relative] = {"link": os.readlink(path)}
            elif stat.S_ISREG(mode):
                digest = hashlib.sha256()
                size = 0
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        if stopped.is_set():
                            raise InterruptedError("下载已取消")
                        digest.update(chunk)
                        size += len(chunk)
                result[relative] = {"sha256": digest.hexdigest(), "size": size, "executable": bool(mode & 0o111)}
            else:
                raise DownloadError("仓库包含不支持的特殊文件")
    return result


class RepositoryDownloader:
    def __init__(self, cache_root, *, owner, token=None, emit=None, check=None,
                 git_timeout=120, idle_timeout=60, total_timeout=1800, attempts=3, poll=None):
        self.cache_root = Path(cache_root)
        self.owner = str(owner)
        self.token = token
        self.emit = emit
        self.check = check
        self.poll = poll
        self.git_timeout = git_timeout
        self.idle_timeout = idle_timeout
        self.total_timeout = total_timeout
        self.attempts = attempts
        self.started = time.monotonic()
        self._last_progress = 0
        self._secrets = [token] if token else []

    def guard(self):
        if self.check:
            self.check()
        if time.monotonic() - self.started >= self.total_timeout:
            raise DownloadError("仓库下载达到总时间预算，请检查网络或代理节点")

    async def progress(self, text, *, force=False):
        self.guard()
        if self.emit and (force or time.monotonic() - self._last_progress >= 3):
            self._last_progress = time.monotonic()
            await self.emit(text)

    def redact(self, text):
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "[redacted]")
        text = re.sub(r"https?://[^\s/@]+:[^\s/@]+@", "https://[redacted]@", text)
        return text[-1200:]

    def environment(self):
        environment = github_git_environment(self.url) or dict(os.environ)
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment["GIT_LFS_SKIP_SMUDGE"] = "0"
        if self.token:
            count = int(environment.get("GIT_CONFIG_COUNT", "0"))
            environment["GIT_CONFIG_COUNT"] = str(count + 1)
            parsed = urlsplit(self.url)
            environment[f"GIT_CONFIG_KEY_{count}"] = f"http.{parsed.scheme}://{parsed.netloc}/.extraheader"
            basic = base64.b64encode(("oauth2:" + self.token).encode()).decode()
            environment[f"GIT_CONFIG_VALUE_{count}"] = "Authorization: Basic " + basic
            self._secrets.append(basic)
        return environment

    async def run_git(self, arguments, *, timeout=None):
        self.guard()
        limit = timeout or self.git_timeout
        process = await asyncio.create_subprocess_exec(
            "git", *arguments, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self.environment(), start_new_session=(os.name != "nt"),
        )
        lines = []
        last_data = time.monotonic()
        async def read(stream, show):
            nonlocal last_data
            buffer = b""
            while chunk := await stream.read(4096):
                last_data = time.monotonic()
                buffer = (buffer + chunk)[-8192:]
                lines.append(chunk.decode("utf-8", errors="replace"))
                if len(lines) > 100:
                    del lines[0]
                if show:
                    message = next((line for line in reversed(re.split(r"[\r\n]+", buffer.decode("utf-8", errors="replace"))) if line.strip()), "")
                    if message:
                        await self.progress("Git 下载 " + self.redact(message))
        stdout = []
        async def read_stdout():
            nonlocal last_data
            while chunk := await process.stdout.read(4096):
                last_data = time.monotonic()
                stdout.append(chunk)
        readers = [asyncio.create_task(read_stdout()), asyncio.create_task(read(process.stderr, True))]
        began = time.monotonic()
        try:
            while process.returncode is None:
                self.guard()
                if time.monotonic() - began > limit:
                    raise DownloadError(f"Git 本次请求超过 {limit} 秒，将尝试恢复下载")
                if time.monotonic() - last_data > self.idle_timeout:
                    raise DownloadError(f"Git 连续 {self.idle_timeout} 秒无传输进度")
                await asyncio.sleep(0.2)
                for reader in readers:
                    if reader.done() and not reader.cancelled() and reader.exception():
                        raise reader.exception()
            await asyncio.gather(*readers)
            output = b"".join(stdout).decode("utf-8", errors="replace")
            if process.returncode:
                message = self.redact("".join(lines))
                if any(fragment in message.lower() for fragment in (
                    "authentication failed", "repository not found", "could not read username",
                    "access denied", "403", "401", "couldn't find remote ref", "not our ref",
                )):
                    raise PermanentDownloadError("仓库权限、地址或版本不可用 " + message)
                raise DownloadError("Git 传输失败 " + message)
            return output.strip()
        finally:
            if process.returncode is None:
                if os.name != "nt":
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                else:
                    # taskkill closes Git's helper processes as well.
                    killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(process.pid), "/T", "/F",
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    await killer.wait()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    if os.name != "nt":
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                    await process.wait()
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    def api_headers(self):
        return {"Accept": "application/vnd.github+json",
                **({"Authorization": "Bearer " + self.token} if self.token else {})}

    async def json_api(self, path):
        url = "https://api.github.com" + path
        for attempt in range(self.attempts):
            self.guard()
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10),
                                             **github_http_options(url)) as client:
                    response = await client.get(url, headers=self.api_headers())
                if response.status_code in (401, 404):
                    raise PermanentDownloadError(f"GitHub 仓库或版本不可访问 HTTP {response.status_code}")
                if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") != "0":
                    raise PermanentDownloadError("GitHub 拒绝访问，请检查仓库权限")
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                if attempt + 1 == self.attempts:
                    raise DownloadError("GitHub 元数据读取失败 " + type(exc).__name__) from exc
                await self.pause(attempt)

    async def pause(self, attempt):
        for _ in range(min(2 ** attempt, 8) * 5):
            self.guard()
            await asyncio.sleep(0.2)

    async def pin(self, reference):
        await self.progress("正在确定仓库提交版本", force=True)
        self.tree_sha = None
        commit = None
        if self.github:
            try:
                data = await self.json_api(f"/repos/{self.github}/commits/{quote(reference, safe='')}")
                commit = data.get("sha", "")
                self.tree_sha = (data.get("commit") or {}).get("tree", {}).get("sha")
            except PermanentDownloadError:
                raise
            except DownloadError:
                await self.progress("GitHub 元数据暂不可用，改用 Git 确定提交", force=True)
        if not commit and SHA.fullmatch(reference):
            commit = reference
        if not commit:
            result = await self.run_git(["ls-remote", "--exit-code", self.url,
                "refs/heads/" + reference, "refs/tags/" + reference, "refs/tags/" + reference + "^{}"], timeout=45)
            refs = {line.split()[1]: line.split()[0] for line in result.splitlines() if len(line.split()) == 2}
            commit = refs.get("refs/heads/" + reference) or refs.get("refs/tags/" + reference + "^{}") or refs.get("refs/tags/" + reference)
        if not commit or not SHA.fullmatch(commit):
            raise PermanentDownloadError("无法确定完整提交版本，未使用未固定版本的源码")
        return commit.lower()

    @contextlib.asynccontextmanager
    async def cache_lock(self, key):
        directory = self.cache_root / ".locks"
        directory.mkdir(parents=True, exist_ok=True)
        stream = (directory / (key + ".lock")).open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                stream.write(b"0")
                stream.flush()
            else:
                import fcntl
            while True:
                self.guard()
                try:
                    if os.name == "nt":
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    await self.progress("正在等待同版本仓库缓存")
                    await asyncio.sleep(0.2)
            yield
        finally:
            stream.close()

    async def valid_cache(self, entry):
        try:
            manifest = json.loads((entry / "manifest.json").read_text(encoding="utf-8"))
            if manifest.get("commit") != self.commit or manifest.get("url") != self.url:
                return False
            if not (entry / "repo").is_dir():
                return False
            actual = await disk_work(lambda stopped: inventory(entry / "repo", stopped))
            if actual != manifest["files"]:
                return False
            if manifest["method"] == "git":
                if await self.run_git(["-C", str(entry / "repo"), "rev-parse", "HEAD"], timeout=30) != self.commit:
                    return False
                await self.run_git(["-C", str(entry / "repo"), "fsck", "--no-reflogs"], timeout=120)
            return True
        except (OSError, ValueError, KeyError, DownloadError):
            return False

    async def git_download(self, work):
        repo = work / "repo"
        repo.mkdir()
        await self.run_git(["init", str(repo)], timeout=30)
        await self.run_git(["-C", str(repo), "remote", "add", "origin", self.url], timeout=30)
        for attempt in range(self.attempts):
            await self.progress(f"下载固定提交 {self.commit[:12]}，Git 尝试 {attempt + 1}/{self.attempts}", force=True)
            try:
                await self.run_git(["-C", str(repo), "fetch", "--progress", "--depth", "1", "--no-tags", "origin", self.commit])
                await self.run_git(["-C", str(repo), "-c", "core.autocrlf=false", "checkout", "--detach", self.commit])
                if await self.run_git(["-C", str(repo), "rev-parse", "HEAD"], timeout=30) != self.commit:
                    raise DownloadError("Git 返回的提交与固定版本不一致")
                return
            except PermanentDownloadError:
                raise
            except DownloadError:
                if attempt + 1 == self.attempts:
                    raise
                await self.progress("Git 传输中断，保留已完成对象后重试", force=True)
                await self.pause(attempt)

    async def archive_download(self, work):
        if not self.github:
            raise DownloadError("此仓库不支持官方归档回退")
        if not self.tree_sha:
            commit_data = await self.json_api(f"/repos/{self.github}/git/commits/{self.commit}")
            if commit_data.get("sha") != self.commit:
                raise DownloadError("GitHub 返回的提交对象与固定版本不一致")
            self.tree_sha = (commit_data.get("tree") or {}).get("sha")
        if not self.tree_sha or not SHA.fullmatch(self.tree_sha):
            raise DownloadError("无法确定完整源码目录，未使用不完整归档")
        tree = await self.json_api(f"/repos/{self.github}/git/trees/{self.tree_sha}?recursive=1")
        if tree.get("truncated"):
            raise DownloadError("GitHub 目录清单被截断，无法验证完整源码归档")
        items = tree.get("tree", [])
        if any(item.get("mode") == "160000" for item in items):
            raise DownloadError("仓库包含子模块，不能用普通 ZIP 替代完整 Git 工作区")
        expected = {item["path"]: item for item in items if item.get("type") == "blob"}
        archive = work / "source.zip"
        url = f"https://codeload.github.com/{self.github}/zip/{self.commit}"
        validator = None
        for attempt in range(self.attempts):
            self.guard()
            received = archive.stat().st_size if archive.exists() else 0
            headers = {"Authorization": "Bearer " + self.token} if self.token else {}
            if received and validator:
                headers["Range"] = f"bytes={received}-"
                headers["If-Range"] = validator
            else:
                received = 0
            await self.progress(f"正在下载官方源码归档，尝试 {attempt + 1}/{self.attempts}", force=True)
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(self.idle_timeout, connect=10),
                        follow_redirects=False, **github_http_options(url)) as client:
                    async with client.stream("GET", url, headers=headers) as response:
                        if response.status_code in (401, 403, 404):
                            raise PermanentDownloadError(f"官方归档不可访问 HTTP {response.status_code}")
                        response.raise_for_status()
                        append = response.status_code == 206 and response.headers.get("Content-Range", "").startswith(f"bytes {received}-")
                        if response.status_code == 206 and not append:
                            raise DownloadError("归档服务器返回错误的续传位置")
                        # GitHub may ignore Range. A 200 response must replace the partial file.
                        if not append:
                            received = 0
                            etag = response.headers.get("ETag", "")
                            validator = etag if etag and not etag.startswith("W/") else None
                        total = int(response.headers.get("content-length") or 0) + received
                        with archive.open("ab" if append else "wb") as stream:
                            async for chunk in response.aiter_bytes(256 * 1024):
                                self.guard()
                                received += len(chunk)
                                if received > 2 * 1024**3:
                                    raise PermanentDownloadError("归档超过 2 GiB 下载限制")
                                await asyncio.to_thread(stream.write, chunk)
                                await self.progress(f"官方归档已下载 {received // (1024*1024)} MiB" +
                                                    (f" / {total // (1024*1024)} MiB" if total else ""))
                break
            except (httpx.HTTPError, DownloadError) as exc:
                if isinstance(exc, PermanentDownloadError) or attempt + 1 == self.attempts:
                    raise
                await self.pause(attempt)
        repo = work / "repo"
        if repo.exists():
            await disk_work(lambda stopped: shutil.rmtree(repo))
        repo.mkdir()
        def extract(stopped):
            seen = set()
            links = []
            count = 0
            with zipfile.ZipFile(archive) as source:
                for item in source.infolist():
                    if stopped.is_set():
                        raise InterruptedError("下载已取消")
                    parts = PurePosixPath(item.filename).parts
                    if not parts or item.filename.startswith("/") or ".." in parts or "\\" in item.filename:
                        raise DownloadError("归档包含不安全路径")
                    if len(parts) == 1 or item.is_dir():
                        continue
                    relative = "/".join(parts[1:])
                    if any(part.lower() == ".git" for part in parts[1:]) or relative in seen or relative not in expected:
                        raise DownloadError("归档文件清单与提交版本不一致")
                    seen.add(relative)
                    meta = expected[relative]
                    count += item.file_size
                    if count > 8 * 1024**3:
                        raise DownloadError("归档展开大小超过 8 GiB 限制")
                    digest = hashlib.sha1(b"blob " + str(item.file_size).encode() + b"\0")
                    target = repo.joinpath(*parts[1:])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    link = meta.get("mode") == "120000"
                    data = bytearray()
                    with source.open(item) as src, contextlib.ExitStack() as stack:
                        dst = None if link else stack.enter_context(target.open("wb"))
                        while chunk := src.read(1024 * 1024):
                            if stopped.is_set():
                                raise InterruptedError("下载已取消")
                            digest.update(chunk)
                            if link:
                                if len(data) + len(chunk) > 65536:
                                    raise DownloadError("归档链接过长")
                                data.extend(chunk)
                            else:
                                dst.write(chunk)
                    if digest.hexdigest() != meta["sha"]:
                        raise DownloadError("官方归档文件内容与固定提交的 Git 对象不一致")
                    if link:
                        links.append((target, bytes(data).decode("utf-8")))
                    else:
                        os.chmod(target, 0o755 if meta.get("mode") == "100755" else 0o644)
                        if target.name == ".gitattributes" and b"filter=lfs" in target.read_bytes().replace(b" ", b""):
                            raise DownloadError("仓库使用 Git LFS，不能静默使用普通源码归档")
                if seen != set(expected):
                    raise DownloadError("官方归档缺少文件，未发布不完整工作区")
                for target, link in links:
                    os.symlink(link, target)
        await disk_work(extract)
        archive.unlink()

    async def workspace_ready(self, url, destination):
        self.url = safe_url(url)
        destination = Path(destination)
        try:
            receipt = json.loads((destination.parent / ".source-receipt.json").read_text(encoding="utf-8"))
            if receipt.get("complete") and receipt.get("url") == self.url and destination.is_dir():
                identity = destination.stat()
                if receipt.get("directory_identity") == [identity.st_dev, identity.st_ino]:
                    return True
        except (OSError, ValueError):
            pass
        if not (destination / ".git" / "index").is_file():
            return False
        try:
            return bool(SHA.fullmatch(await self.run_git(
                ["-C", str(destination), "rev-parse", "--verify", "HEAD^{commit}"], timeout=30)))
        except DownloadError:
            return False

    async def prepare(self, url, reference, destination):
        async def monitor():
            while True:
                self.guard()
                if self.poll:
                    await self.poll()
                await asyncio.sleep(0.5)
        worker = asyncio.create_task(self._prepare(url, reference, destination))
        watcher = asyncio.create_task(monitor())
        try:
            done, _ = await asyncio.wait({worker, watcher}, timeout=self.total_timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                watcher.result()
            if worker in done:
                return worker.result()
            raise DownloadError("仓库下载达到总时间预算，请检查网络或代理节点")
        finally:
            for task in (worker, watcher):
                if not task.done():
                    task.cancel()
            await asyncio.gather(worker, watcher, return_exceptions=True)

    async def _prepare(self, url, reference, destination):
        self.url = safe_url(url)
        parsed = urlsplit(self.url)
        original = urlsplit(url)
        if not self.token and original.password:
            self.token = unquote(original.password)
            self._secrets.append(self.token)
        path = parsed.path.removesuffix(".git").strip("/")
        self.github = path if parsed.hostname == "github.com" and len(path.split("/")) == 2 else None
        self.commit = await self.pin(reference)
        key = hashlib.sha256((self.owner + "\0" + self.url + "\0" + self.commit).encode()).hexdigest()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        entry = self.cache_root / key
        async with self.cache_lock(key):
            if await self.valid_cache(entry):
                await self.progress("复用已校验的完整仓库缓存 " + self.commit[:12], force=True)
            else:
                if entry.exists():
                    await disk_work(lambda stopped: shutil.rmtree(entry))
                work = self.cache_root / (".partial-" + uuid.uuid4().hex)
                work.mkdir()
                try:
                    method = "git"
                    try:
                        await self.git_download(work)
                    except PermanentDownloadError:
                        raise
                    except DownloadError:
                        await self.progress("Git 重试未完成，切换为同一提交的 GitHub 官方源码归档", force=True)
                        await self.archive_download(work)
                        method = "github-archive"
                    files = await disk_work(lambda stopped: inventory(work / "repo", stopped))
                    manifest = {"url": self.url, "commit": self.commit, "method": method, "files": files}
                    (work / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                    os.replace(work, entry)
                finally:
                    if work.exists():
                        await disk_work(lambda stopped: shutil.rmtree(work))
            manifest = json.loads((entry / "manifest.json").read_text(encoding="utf-8"))
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(".checkout-" + uuid.uuid4().hex)
            backup = destination.with_name(".previous-" + uuid.uuid4().hex)
            published = False
            try:
                def copy(stopped):
                    def copy_file(src, dst):
                        if stopped.is_set():
                            raise InterruptedError("下载已取消")
                        return shutil.copy2(src, dst)
                    shutil.copytree(entry / "repo", temporary, symlinks=True, copy_function=copy_file)
                await disk_work(copy)
                self.guard()
                if destination.exists():
                    os.replace(destination, backup)
                try:
                    os.replace(temporary, destination)
                    published = True
                except BaseException:
                    if backup.exists():
                        os.replace(backup, destination)
                    raise
                identity = destination.stat()
                receipt = {"url": self.url, "commit": self.commit, "method": manifest["method"], "complete": True,
                           "directory_identity": [identity.st_dev, identity.st_ino]}
                receipt_path = destination.parent / ".source-receipt.json"
                receipt_temp = receipt_path.with_name(".receipt-" + uuid.uuid4().hex)
                try:
                    receipt_temp.write_text(json.dumps(receipt), encoding="utf-8")
                    os.replace(receipt_temp, receipt_path)
                finally:
                    receipt_temp.unlink(missing_ok=True)
                await self.progress("仓库准备完成 " + self.commit[:12] +
                    ("（官方源码快照，不含 Git 历史）" if manifest["method"] != "git" else ""), force=True)
                return str(destination)
            finally:
                for path in (temporary, backup):
                    if path == backup and not published:
                        continue
                    if path.exists():
                        await disk_work(lambda stopped, path=path: shutil.rmtree(path))

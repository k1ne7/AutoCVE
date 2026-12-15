# Repository downloads

HTTP(S) repository imports resolve an immutable commit before downloading. Git fetch retries transient failures up to three attempts. Permission and missing-revision errors stop retries. A GitHub import may fall back to the official codeload archive of the same commit.

The archive is checked against GitHub's complete tree listing. Each file must match its Git blob ID. Truncated listings, missing or extra files, unsafe archive paths, submodules and Git LFS attributes prevent an archive from being silently accepted as a full Git checkout. Archive mode is recorded explicitly and does not contain Git history. Other Git hosts use Git transport without a GitHub archive fallback. Existing SSH behavior is retained.

Completed downloads are cached under the managed projects volume, inside `.auditai_workspaces/.repository_cache`. Cache keys include the owner, repository URL and commit. A manifest validates files before reuse. Git caches also undergo Git object checks. Cross-process locks prevent simultaneous publication of the same cache entry.

A new workspace is prepared separately and published after completion. Failed downloads and cancelled imports preserve the previous workspace. Partial directories are never marked complete. Workspace receipts record the source URL, commit, transport and directory identity. Agent-modified working copies remain distinct from the download cache.

Default limits are three Git attempts, 120 seconds per Git command, 60 seconds without Git progress or archive data, and a 1,800-second overall import budget. Temporary API failures use bounded retries. Authentication failures do not enter the transient retry loop. Archive retries use conditional Range requests only when a strong ETag is available. A server that ignores Range causes the partial archive to be replaced, never concatenated with a complete response.

Git processes run asynchronously. Cancellation and timeout terminate their process group, including helpers. One-click import status reports the current transport, retry and transfer progress. A separate cancellation poll continues while network reads are waiting. No vulnerability analysis is launched by the downloader.

Optional GitHub proxy settings are read from `backend/github-network.json`. Copy `backend/github-network.example.json` to that name and enable it for a local deployment. The file is ignored by Git. Docker Desktop can reach a host-side Clash mixed port using `socks5h://host.docker.internal:7897`. Keep this configuration outside public commits. It applies to GitHub import traffic without modifying model gateway routing. Existing deployments must synchronize the configuration into `/app/github-network.json` or mount it there.

Run the downloader tests from the backend directory.

```bash
python -m unittest discover -s tests -p test_repository_download.py -v
```

The suite covers retries, cancellation, process cleanup, protected workspace replacement, corrupted caches, concurrent imports, version checks, conditional archive resume, ignored ranges, unsafe paths, symlinks, submodules and LFS handling.

Network limitations remain. An archive fallback cannot create bandwidth, and downloads may still exceed the overall budget on a very slow connection. Do not interpret a successful small-repository test as proof that every large repository can finish within the budget. The implementation does not skip large files or silently reduce source coverage.

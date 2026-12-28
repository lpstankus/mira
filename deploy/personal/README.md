# Personal GitHub reviewer

This fork adds a private GitHub App that polls the repositories selected at installation. The dashboard listens on the host's loopback interface. There is no public webhook, tunnel or GitHub Actions runner.

## How it works

- Set `MIRA_GITHUB_AUTHOR_ID` to one numeric GitHub account ID. The server verifies the PR author's ID, including when someone else updates the PR. Only that account can invoke commands or contribute new human feedback. Forks, drafts and missing identities are excluded.
- `MIRA_GITHUB_POLL_SECONDS` enables polling. The first scan records the existing open heads without posting. New ready PRs, new commits and drafts becoming ready trigger a review on a subsequent scan. Paused PRs and the normal review filters still apply. Polling is sequential, so a long review can delay later scans.
- Mention the actual App slug followed by `review` to review an existing PR or retry after a failure. The command permission policy still applies. Inline replies also require a mention. The poller learns from feedback when a tracked PR merges. A PR that opens and closes between scans will be missed.
- Before reviewing, Mira indexes the default branch at a fixed commit, reuses unchanged file summaries and stores the graph, learning history and poll checkpoints locally. Large initial indexes can consume significant subscription quota. A failed refresh falls back to available context. Code passes through the configured Codex account.
- `llm.critique_model` selects an independent model invocation for grading inline findings. Set it to another available Codex model for cross-model verification. The example uses the CLI default for both. Mira retains its existing policy for evidence grades, including keeping draft findings if grading fails.
- `llm.codex_persistent_home` lets Codex refresh a **dedicated** login. Shell tools and web search are disabled in this mode. Never mount your everyday Codex home or share a copied refresh token between hosts.

## Install

Use one Linux host with Docker, Python 3, and GitHub CLI authenticated as the review author. Run from the fork root. Keep state outside the build context.

```sh
docker build --build-arg CODEX_VERSION=0.180.0 -t mira-personal:local .
install -d -m 700 ~/.local/share/mira-personal
install -m 600 deploy/personal/mira.yaml ~/.local/share/mira-personal/mira.yaml
deploy/personal/run login
python3 deploy/personal/register.py
```

For organization-owned repositories, append `--org ORGANIZATION` to the registration command. A private App belongs to one account. For a remote host, connect with `ssh -L 8976:127.0.0.1:8976 -L 8742:127.0.0.1:8742 HOST` before running these commands. Open the printed registration link in your browser, verify the owner, then install on selected repositories. The callback saves the key directly on the host. See [GitHub's manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest).

The registration requests read access to contents and issues, and write access to checks and pull requests. Keep the GitHub App private. If configuring it manually, disable webhooks and store the private key in `~/.local/share/mira-personal/github.pem`. Create `github.env` in the same directory containing only `MIRA_GITHUB_APP_ID` and `MIRA_GITHUB_AUTHOR_ID` as numeric assignments. Restrict both files to mode 600.

```sh
deploy/personal/run start
deploy/personal/run status
docker logs --tail 50 mira-personal
```

Open <http://127.0.0.1:8742>. The initial admin password is in `~/.local/share/mira-personal/indexes/initial_admin_password`. Change it after login. Use `deploy/personal/run stop` to remove the container while retaining state. To upgrade, build the new image, stop the previous container and start again.

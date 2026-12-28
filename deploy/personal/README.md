# Personal GitHub reviewer

This fork adds a private GitHub App that delivers webhooks for the repositories selected at installation. Tailscale Funnel publishes the `/github/webhook` path and nothing else. The dashboard listens on the host's loopback interface.

## How it works

- Set `MIRA_GITHUB_AUTHOR_ID` to one numeric GitHub account ID. The server verifies the PR author's ID, including when someone else updates the PR. Only that account can invoke commands or contribute new human feedback. Forks, drafts and missing identities are excluded.
- Every delivery must carry a valid signature from the App's webhook secret. Unsigned requests are rejected before any work starts.
- Opening or reopening a PR, pushing to it, or marking a draft ready triggers a review. Existing PRs stay untouched until one of those happens. Paused PRs and the normal review filters still apply.
- Reviews and questions are processed one at a time, while pause and resume take effect immediately. A push that arrives during a review waits for its turn. If an earlier review already covered the live head, the queued one is skipped.
- Mention the actual App slug followed by `review` to review an existing PR or retry after a failure. The command permission policy still applies. Inline replies also require a mention. Mira learns from feedback when a PR merges.
- The queue lives in memory and GitHub does not retry failed deliveries. After downtime or a restart, use the mention command, or redeliver from the App's Advanced settings page.
- Before reviewing, Mira indexes the default branch at a fixed commit, reuses unchanged file summaries and stores the graph and learning history locally. Large initial indexes can consume significant subscription quota. A failed refresh falls back to available context. Code passes through the configured Codex account.
- `llm.critique_model` selects an independent model invocation for grading inline findings. Set it to another available Codex model for cross-model verification. The example uses the CLI default for both. Mira retains its existing policy for evidence grades, including keeping draft findings if grading fails.
- `llm.codex_persistent_home` lets Codex refresh a **dedicated** login. Shell tools and web search are disabled in this mode. Never mount your everyday Codex home or share a copied refresh token between hosts.

## Install

Use one Linux host with Docker, Python 3, Tailscale, jq, and GitHub CLI authenticated as the review author. Run from the fork root. Keep state outside the build context.

```sh
docker build --build-arg CODEX_VERSION=0.180.0 -t mira-personal:local .
install -d -m 700 ~/.local/share/mira-personal
install -m 600 deploy/personal/mira.yaml ~/.local/share/mira-personal/mira.yaml
deploy/personal/run login
sudo tailscale up --operator="$USER" --accept-dns=false
deploy/personal/run funnel
python3 deploy/personal/register.py
```

The first `funnel` run prints a link to enable Funnel for your tailnet. Funnel is available on every Tailscale plan. The host's `ts.net` name becomes public. Disable key expiry for this host in the Tailscale admin console, or deliveries stop when its key expires. Funnel applies to the whole port, so the command refuses to run if this host already serves something else on port 443. To unpublish the webhook, run `tailscale funnel --https=443 --set-path=/github/webhook off`.

For organization-owned repositories, append `--org ORGANIZATION` to the registration command. A private App belongs to one account. For a remote host, connect with `ssh -L 8976:127.0.0.1:8976 -L 8742:127.0.0.1:8742 HOST` before running these commands. Open the printed registration link in your browser, verify the owner, then install on selected repositories. The callback saves the key directly on the host. See [GitHub's manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest).

The registration requests read access to contents and issues, and write access to checks and pull requests. Keep the GitHub App private. If configuring it manually, set the webhook URL to `https://HOST.TAILNET.ts.net/github/webhook`, subscribe to pull request, issue comment, pull request review comment and repository events, and store the private key in `~/.local/share/mira-personal/github.pem`. Create `github.env` in the same directory containing `MIRA_GITHUB_APP_ID` and `MIRA_GITHUB_AUTHOR_ID` as numeric assignments, plus `MIRA_WEBHOOK_SECRET`. Restrict both files to mode 600.

```sh
deploy/personal/run start
deploy/personal/run status
docker logs --tail 50 mira-personal
```

Open <http://127.0.0.1:8742>. The initial admin password is in `~/.local/share/mira-personal/indexes/initial_admin_password`. Change it after login. Use `deploy/personal/run stop` to remove the container while retaining state. To upgrade, build the new image, stop the previous container and start again.

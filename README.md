**note: this was vibe coded using DeepSeek v4.1 flash 1017**  
Human review was performed.  
This is released under the CC0 license. Please review it if you're not familiar.  

# The Lounge .deb mirror

A small, dependency-free Python tool that mirrors The Lounge's Linux `.deb`
packages into **one flat static site**:

```
index.html
_redirects
wrangler.jsonc
.assetsignore
stable/
    Packages, Packages.gz, Release, SHA256SUMS, index.html,
    latest.txt, thelounge.list, thelounge.sources
testing/
    ...
```

- `stable/` contains the newest stable release that ships a `.deb`.
- `testing/` contains the newest pre-release/RC that ships a `.deb`.
- Package archives are **not committed**; `_redirects` points every package
  path at the original GitHub release asset, and Cloudflare redirects the
  download.

Everything is committed and pushed to **`main`**. There are no channel or
deploy branches.

Current upstream state (at the time this was written):

- `stable`: **4.5.2** — `thelounge_4.5.2_all.deb`
- `testing`: **4.5.2~rc.1** — `thelounge_4.5.2.rc.1_all.deb`
- `v4.6.0-pre.2` and `v4.6.0-pre.1` exist but have **no `.deb` assets**, so they
  are skipped. The tool logs this.
- The testing RC is older than stable, so the tool warns. That is expected when
  upstream has no newer pre-release package.

## How the channels are split

- A release is **stable** when its tag is `vX.Y.Z` and GitHub does not mark it as
  a pre-release.
- A release is **testing** when its tag ends in `-pre.N`, `-rc.N` (or `-beta` /
  `-alpha`) or GitHub marks it as a pre-release.
- Releases without a matching `.deb` are skipped.
- The newest release in each channel that has a `.deb` wins. `--keep N` retains
  the newest N such releases per channel.

The `.deb` control version is used verbatim, e.g. the RC asset
`thelounge_4.5.2.rc.1_all.deb` has package version `4.5.2~rc.1`. Debian's `~`
ordering means `4.5.2~rc.1` sorts before `4.5.2`, as intended.

## Quick start

```bash
cd ~/Documents/Default\ Project/tools/thelounge-deb-mirror

# Sync + daily cron at 04:47
./install.sh --credential-file ~/domains/obsidian-repo/.git/credentials

# Or use a systemd user timer
./install.sh --mode systemd --credential-file ~/domains/obsidian-repo/.git/credentials
```

Defaults:

| Setting | Value |
| --- | --- |
| Local repo | `~/domains/thelounge-repo` |
| Remote | `https://github.com/dwpd/thelounge-repo.git` |
| Channel base URL | `https://thelounge-repo.peterborough.dev/` |
| Schedule | Daily at 04:47 |
| Retention | 1 release per channel |

## Options

| Option | Default | Description |
| --- | --- | --- |
| `--dest DIR` | `~/domains/thelounge-repo` | Local Git repository |
| `--remote URL` | `https://github.com/dwpd/thelounge-repo.git` | Git origin |
| `--base-url URL` | `https://thelounge-repo.peterborough.dev/` | Channel URLs are `<base>/stable/` and `<base>/testing/` |
| `--stable-url URL` | derived | Override the stable channel base URL |
| `--testing-url URL` | derived | Override the testing channel base URL |
| `--keep N` | `1` | Releases retained per channel |
| `--worker-name NAME` | `thelounge-repo` | Worker name written to `wrangler.jsonc` |
| `--credential-file PATH` | none | Set the repo-local `credential.helper` to a store file |
| `--no-git` | off | Generate files without committing/pushing |

`GITHUB_TOKEN` / `GH_TOKEN` raise the GitHub API rate limit.

## Git automation

On every run:

1. Fetch `origin`, reset `main` to `origin/main`, and clean untracked files.
2. Regenerate the flat site and both channel directories.
3. `git add -A`, commit with `updated to latest release` only if files changed.
4. Push `main` only when it is ahead.

Generated files are deterministic (no "generated at" timestamps), so a run with
no new release performs no commit and no push.

`.deb` archives are ignored via `.gitignore` and never tracked. Any accidentally
tracked `.deb` is removed from the index before committing.

If the repository has no credential helper, HTTPS pushes fail without prompting
(the tool sets `GIT_TERMINAL_PROMPT=0` so cron cannot hang). Use
`--credential-file`, a global helper, or an SSH remote.

## Cloudflare deployment

Deploy the **`main`** branch as static assets. `wrangler.jsonc` sets:

```jsonc
{
  "name": "thelounge-repo",
  "compatibility_date": "2026-12-08",
  "assets": {
    "directory": "."
  }
}
```

`wrangler deploy` then reads the repo root; `.assetsignore` keeps `.git`,
`README.md`, `wrangler.jsonc`, and local `.deb` files out of the upload.

If the Worker project is not named `thelounge-repo`, regenerate with the real
name:

```bash
./mirror.py --worker-name <project-name>
```

Then make sure the Worker's production branch is **`main`**.

The `.deb` request should return `302` with a `location:` pointing at
`github.com/thelounge/thelounge/releases/...`.

## Using apt

Stable:

```bash
echo "deb [trusted=yes] https://thelounge-repo.peterborough.dev/stable/ ./" \
  | sudo tee /etc/apt/sources.list.d/thelounge-stable.list
sudo apt update
sudo apt install thelounge
```

Testing:

```bash
echo "deb [trusted=yes] https://thelounge-repo.peterborough.dev/testing/ ./" \
  | sudo tee /etc/apt/sources.list.d/thelounge-testing.list
sudo apt update
sudo apt install thelounge
```

Enable **one** channel at a time unless you understand the version ordering.
Because pre-releases use `~` (e.g. `4.5.2~rc.1`), stable `4.5.2` wins if both
sources are enabled.

Ready-made source files are generated in each directory as `thelounge.list`
(one-line) and `thelounge.sources` (deb822). Do not put the one-line form in a
`.sources` file — apt will report `Malformed stanza ... (type)`.

## Local testing

The real `.deb` stays next to the generated metadata (ignored by Git), so you can
test without the Worker:

```bash
echo "deb [trusted=yes] file://$HOME/domains/thelounge-repo/stable ./" \
  | sudo tee /etc/apt/sources.list.d/thelounge-local.list
sudo apt update
apt-cache policy thelounge
```

## Scheduling

Default cron entry (daily at 04:47):

```
47 4 * * * /usr/bin/python3 ".../mirror.py" --dest ".../thelounge-repo" ... # managed: thelounge-deb-mirror
```

Logs: `~/.local/state/thelounge-deb-mirror/cron.log`.

Systemd user timer:

```bash
./install.sh --mode systemd --credential-file ...
systemctl --user list-timers thelounge-deb-mirror.timer
journalctl --user -u thelounge-deb-mirror.service
```

User timers require lingering to run while logged out:

```bash
sudo loginctl enable-linger "$USER"
```

## Troubleshooting

- **`Could not detect a directory containing static files`** — Wrangler was run
  without a config or on a branch other than `main`. `wrangler.jsonc` exists on
  `main`; make sure the Worker's production branch is `main` and retry.
- **`testing` is not newer than `stable`** — expected while upstream's newest
  pre-releases lack `.deb` assets. The log names the skipped releases.
- **No `.deb` in testing** — no pre/rc release currently ships a package; the
  directory is removed from the site.
- **Push rejected (large file)** — a `.deb` got into history. Remove it with
  `git filter-repo --path '*.deb' --invert-paths`, then push. The tool untracks
  any tracked `.deb` automatically.
- **Authentication fails** — configure `--credential-file`, a global credential
  helper, or an SSH remote. Cron is non-interactive.
- **404 for a `.deb` on the Worker** — the root `_redirects` is missing or the
  Worker is not deployed at the expected path. Check the 302 with `curl -I`.
- **GitHub API rate limit** — set `GITHUB_TOKEN` in the cron/systemd environment.
- **`Malformed stanza` in apt** — one-line `deb ...` syntax in a `.sources`
  file. Use `thelounge.sources` (deb822) or name the one-line file `.list`.

## Files

| File | Purpose |
| --- | --- |
| `mirror.py` | Sync, channel split, redirects, flat site, git push |
| `install.sh` | First sync + cron/systemd installation |
| `README.md` | This document |

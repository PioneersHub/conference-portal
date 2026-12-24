---
icon: lucide/git-branch
---

# CI/CD pipeline

This repository serves several conference sites, such as `talks.pycon.de` and
`videos.pydata-berlin.org`. GitHub Actions builds one shared container image and deploys it to the
site named in a git tag.

## Pipeline overview

```mermaid
flowchart TD
    PR[Pull request] --> checks_pr["ci.yml -> checks.yml: ruff, format, zuban, pytest"]

    tag["Push tag &lt;target&gt;/&lt;version&gt;<br/>(or run workflow manually)"] --> parse["deploy.yml: parse + validate target"]
    parse --> merged["Commit must be an<br/>ancestor of main"]
    merged --> checks[Quality gate checks]
    checks --> build["Build & push ONE shared image<br/>to GHCR (tagged by git sha)"]
    build --> approve["environment = &lt;target&gt;:<br/>manual approval"]
    approve --> ssh["ssh &lt;forced-command key&gt;<br/>deploy-event &lt;target&gt; &lt;git-sha&gt;"]
```

To deploy a site, push a git tag named `<target>/<version>`:

```bash
git tag talks.pycon.de/2026.06.03
git push origin talks.pycon.de/2026.06.03
```

`<target>` selects the site and its GitHub Environment. `<version>` is any unique label such as a
date or build number. The deployed image uses the git commit SHA (Secure Hash Algorithm) rather than
the version label. You can also trigger the workflow from the Actions tab and choose a target.

## One image for many sites

The container image holds no site-specific configuration. Each server supplies `DEFAULT_EVENT`,
`ALLOWED_HOSTS`, `CONTAINER_PREFIX`, branding, and volume paths in its own `.env` file.

Each build publishes two container images to GHCR (GitHub Container Registry) using the same tag,
the full 40-character git SHA:

- `ghcr.io/pioneershub/conference-portal`: the runtime Django app running under uvicorn.
- `ghcr.io/pioneershub/conference-portal-static`: a `scratch` image holding only the collected
    static files.

Because both images share one build and one tag, the `staticfiles.json` manifest inside the app
image always matches the files that Nginx serves. Each site pins its own `IMAGE_TAG=<sha>` in
`.env`, so different sites can run different commits at the same time.

The build job pushes both images in one `docker buildx bake` call with the built-in `GITHUB_TOKEN`
(`packages: write`). It builds every layer afresh: every job on `main` can write to the GitHub
Actions cache, so a release must not take layers from it.

### Public or private packages

GHCR creates every new package as private. The server can use the packages either way, but with
private packages it needs a login. Whether they are public or private, never push an image built on
a laptop to them, because it can contain untracked local files.

**Public packages** need no login on the server, so nothing can expire. This is the simpler choice,
and it reveals nothing new: the images hold only code from this public repository, its public
dependencies, and generated files.

1. An organization owner allows public packages: organization Settings, then Packages, then Package
    Creation. Until then, the "Public" option is disabled.
2. After the first build, open the settings of each package on GitHub, then Danger Zone, then Change
    visibility. GitHub offers this only in the browser. A public package cannot be made private
    again.

**Private packages** need a login on the server while a deploy downloads the images:

1. Create a [classic token](https://github.com/settings/tokens/new?scopes=read:packages) with only
    the `read:packages` scope. GHCR does not accept fine-grained tokens. Set a short expiry:
    PioneersHub refuses classic tokens that are valid for more than 366 days.

2. Start the deploy and wait until the build has finished and the run asks for approval. Then log in
    on `<server>` as `<deploy-user>`, and paste the token as the password:

    ```bash
    docker login ghcr.io -u <github-username>
    ```

3. Check that both images download. `Login Succeeded` is not enough: it also appears for a token
    that the organization refuses. `<image-tag>` is on the summary page of the deploy run.

    ```bash
    docker pull ghcr.io/pioneershub/conference-portal:<image-tag>
    docker pull ghcr.io/pioneershub/conference-portal-static:<image-tag>
    ```

4. Approve the deploy. When it has finished, remove the login, again on `<server>` as
    `<deploy-user>`:

    ```bash
    docker logout ghcr.io
    ```

Docker stores the token unencrypted in `~/.docker/config.json`, and it can read every package that
its GitHub account can read. Everyone who can log in as `<deploy-user>` can use it, so do not leave
it on the server between deploys.

If a deploy stops with `denied`, the server could not download the images. Nothing has changed on
the site. Fix the access, then choose "Re-run failed jobs" on the run page and approve it again.

## Security design

- Pull-based deploy: CI publishes images and the server pulls them. A compromised workflow gets no
    interactive shell on the host.
- Main branch only: the `setup` job rejects any commit that is not an ancestor of `main`. This
    guards against mistakes, not against someone with write access: the check is part of the
    workflow file, and GitHub takes that file from the tagged commit. The rules of the environment
    (step 5) are what holds.
- Target pinned per SSH key: each site key in `authorized_keys` forces
    `command="/usr/local/bin/deploy-event <target>"`. The server controls the target name and allows
    only a hex git SHA from CI, with no shell, port forwarding, or rsync.
- Isolated environments: each site has its own GitHub Environment, SSH secrets, and required
    reviewer.
- Server-side secrets: production `.env` files stay on each server and never enter GitHub.
- Signed provenance: each build publishes a signed attestation (proof of build origin) tying the
    image digests to this repository and commit. `deploy-event` refuses an image without one. It
    proves which commit was built, not that somebody reviewed that commit.
- Vulnerability scan and SBOM (Software Bill of Materials): Trivy scans each image and uploads
    results to the Security tab alongside the deploy so a newly disclosed base-image vulnerability
    never blocks an urgent conference hotfix.
- Automatic rollback: if the new container cannot start or fails its health check, `deploy-event`
    reverts `.env` to the previous SHA and confirms the old container returns healthy.

______________________________________________________________________

## One-time setup

Complete steps 1 through 6 once per target site, and
[set up the provenance check](#verifying-provenance-on-the-server) once per server. Replace
`<target>` with the site domain, `<deploy-user>` with the deploy account on that host, and
`<server>` with the management address of that host.

The deploy account is in the `docker` group, and whoever may start containers can become root on the
host. Treat its password and keys like those of root.

### 1. Generate a per-target CI deploy key

Run this command on your laptop, in a directory outside this repository so that the private key
cannot be committed by accident. The key has no passphrase, because CI cannot type one:

```bash
ssh-keygen -t ed25519 -f ci-<target> -C "ci-deploy@<target>" -N ""
```

This creates the private key `ci-<target>`, which goes into GitHub in step 5, and the public key
`ci-<target>.pub`, which goes onto the server in step 2. Delete both files after step 5.

### 2. Install the public key pinned to the target

Append this single line to `~<deploy-user>/.ssh/authorized_keys` on `<server>`:

```text
command="/usr/local/bin/deploy-event <target>",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty <contents of ci-<target>.pub>
```

The `command=` option forces every connection with this key to run `deploy-event <target>`. The
commit SHA arrives in `$SSH_ORIGINAL_COMMAND`.

### 3. Install the deploy script once per server

Inspect `REGISTRY` and `ALLOWED_TARGETS` in
[`docker/deploy/deploy-event.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/deploy/deploy-event.sh).
The script derives `COMPOSE_DIR=~/<target>` and `STATIC_DIR=/var/cache/<target>/staticfiles` from
the target name. CI does not install it, so repeat this step whenever the script changes in the
repository. If the server has another version than the deployed commit, the run page shows a
warning. After a rollback to an older release that is normal: keep the newer script.

Copy and install the script on `<server>`:

```bash
scp docker/deploy/deploy-event.sh <server>:/tmp/deploy-event
ssh <server> 'sudo install -o root -g root -m 0755 /tmp/deploy-event /usr/local/bin/deploy-event && rm /tmp/deploy-event'
```

### 4. Ownership so the deploy needs no sudo

Make sure that `<deploy-user>` owns the compose directory and static cache directory and belongs to
the `docker` group:

```bash
ssh <server> '
  sudo mkdir -p /var/cache/<target>/staticfiles
  sudo chmod -R u=rwX,go=rX /var/cache/<target>/staticfiles
  sudo chown -R <deploy-user>: /var/cache/<target>/staticfiles
  id -nG <deploy-user> | grep -qw docker || echo "WARN: <deploy-user> is not in the docker group"
'
```

`<deploy-user>` writes the static files. Nginx only reads them, and the modes let every account do
that, so it does not matter whether Nginx runs as `nginx` or `www-data`. Run all the commands even
if the directory exists: files that only Nginx could read become unreadable to it when the owner
changes, unless the modes change too.

Do not make the Nginx user the owner. That breaks the next deploy because `deploy-event` cannot
write new assets. [`ensure_permissions.sh`](index.md#ensure_permissionssh) makes the same change
when you pass `APP_DOMAIN=<target>` and `DEPLOY_USER=<deploy-user>`, and also sets up the media and
log directories.

### 5. Configure the GitHub Environment and secrets

1. Open repository Settings, then Environments, then New environment.
2. Name the environment to match `<target>` exactly (for example `talks.pycon.de`).
3. Add the maintainer as a required reviewer, and turn off "Allow administrators to bypass
    configured protection rules". A deploy that somebody else starts then waits for the maintainer.
    With a second maintainer, add both and turn on "Prevent self-review", so that nobody can
    approve a deploy that they started. With only one, leave it off, or that person cannot deploy.
4. Under "Deployment branches and tags", choose "Selected branches and tags" and add the tag pattern
    `<target>/*` and the branch `main`. Without `main`, starting the workflow by hand stops
    working.
5. Add these four environment secrets:

| Secret            | Value                                           |
| ----------------- | ----------------------------------------------- |
| `SSH_DEPLOY_KEY`  | Full contents of the private `ci-<target>` file |
| `SSH_HOST`        | Management address of `<server>`                |
| `SSH_USER`        | Unprivileged deploy account on `<server>`       |
| `SSH_KNOWN_HOSTS` | Public host key of `<server>` (see below)       |

`SSH_KNOWN_HOSTS` lets GitHub check that it is talking to the real server, because the workflow
refuses to connect to a host it does not know. Run this on your laptop, with exactly the address
used for `SSH_HOST`:

```bash
ssh-keyscan -p 22 -t ed25519 <management-address> | tee /dev/stderr | ssh-keygen -lf -
```

It prints the host key, a line that starts with `<management-address> ssh-ed25519`, and then its
`SHA256:` fingerprint.

`ssh-keyscan` trusts whatever answers, so compare the fingerprint with the one the server reports
for itself. On `<server>`, run:

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

If both `SHA256:` values match, paste the host key line into the secret. Update the secret whenever
the server is reinstalled or its host key changes.

Keep all four values as secrets because the management host and deploy account name are not public.
The deploy workflow checks for all four secrets before connecting and stops right away if any secret
is missing.

Then protect the tags that start a deploy, once per repository: Settings, then Rules, then Rulesets,
then New tag ruleset. Restrict creations, updates, and deletions of `<target>/**/*` for every
target, and let only maintainers bypass the rule.

### 6. Prepare the site for its first deploy

`deploy-event` changes only `IMAGE_NAME` and `IMAGE_TAG` in `.env`. It never copies `compose.yaml`
or other settings to the server, so `~/<target>/compose.yaml` and `~/<target>/.env` must exist (see
[Production deployment](index.md)). The `.env` file holds every production secret, so `deploy-event`
stops unless only `<deploy-user>` can read it. On `<server>`, as `<deploy-user>`:

```bash
chmod 600 ~/<target>/.env
```

When a release changes `docker/compose.yaml` or needs a new setting, update the server by hand
before you deploy it. New PostgreSQL and Redis images reach a server only this way. If the file on
the server differs from the one of the release, the deploy goes on and the run page shows a warning.
Copy the folder `docker/postgres` together with it: on a new server, it creates the database account
of the app. PostgreSQL runs it by itself only for an empty database, so on a server with data follow
[Update a server that already runs](operations.md#update-a-server-that-already-runs) instead. Keep
settings of one server out of `compose.yaml`: put them into a `compose.override.yaml` next to it,
which Docker Compose reads too.

A failed deploy rolls back to the `IMAGE_TAG` in `.env`, but only if that looks like a commit SHA.
If the site already runs an image that was deployed by hand, with a tag such as `latest`, the first
CI deploy has nothing to roll back to. Give the running image a usable tag first. On `<server>`, as
`<deploy-user>`, with `<prefix>` being `CONTAINER_PREFIX` from `.env`:

```bash
cd ~/<target> &&
  cp -p .env .env.before-ci &&
  image="$(docker inspect -f '{{.Image}}' <prefix>-django)" &&
  tag="$(echo "$image" | cut -c8-19)" &&
  docker tag "$image" "ghcr.io/pioneershub/conference-portal:$tag" &&
  sed -i -E '/^IMAGE_(NAME|TAG)=/d' .env &&
  printf '\nIMAGE_NAME=ghcr.io/pioneershub/conference-portal\nIMAGE_TAG=%s\n' "$tag" >> .env &&
  docker compose config --images
```

The tag is the start of the image ID, which has the same form as a commit SHA. The last command must
list `ghcr.io/pioneershub/conference-portal` with that tag. The running container is not touched. If
a command fails, the ones after it do not run.

### 7. Protect the main branch

The deploy workflow accepts only commits on `main`, so production is as well protected as that
branch. In the ruleset for `main`:

- Require the jobs of the `ci` workflow as status checks.
- Require a pull request with an approval, dismiss approvals when new commits arrive, and require
    approval of the most recent push. Otherwise code can change after the review.
- Require review from code owners. The file `.github/CODEOWNERS` names the maintainer for every
    path. Without this rule, any account with write access can approve the change of another one.
- Keep the list of those who may bypass the rules short, and choose "For pull requests only" there.
    Every bypass is code without a review.

GitHub lets nobody approve their own pull request. So as long as there is only one maintainer, that
person has to be on the bypass list to merge their own changes. "For pull requests only" still stops
a direct push to `main`, so each change has a pull request where the checks can run first.

Under Settings, then Actions, then General, set the workflow permissions to read-only and do not let
GitHub Actions approve pull requests. Every job here asks for the permissions it needs.

______________________________________________________________________

## Verifying provenance on the server

Each build writes a signed
[build provenance attestation](https://docs.github.com/actions/security-guides/using-artifact-attestations-to-establish-provenance-for-builds)
to GitHub and GHCR. `deploy-event` checks it before it deploys an image: GitHub built the image,
with this workflow, from the commit being deployed. A tag in the registry alone proves nothing,
because everyone who may push packages can move it. Without the setup below, `deploy-event` stops
before it changes anything.

Use an account with `sudo` on `<server>`, except where a step says otherwise:

1. Install the GitHub CLI from
    [GitHub's own package repository](https://github.com/cli/cli/blob/trunk/docs/install_linux.md#debian).
    Do not use the package that Ubuntu 24.04 ships: it is too old and has no `gh attestation`
    command.

2. On GitHub, create a [fine-grained token](https://github.com/settings/personal-access-tokens/new)
    with read-only access to public repositories and no other permissions. The GitHub CLI needs a
    token even for public images. If the packages are private, `<deploy-user>` must also be
    [logged in to the registry](#public-or-private-packages) for step 4. Log out after it.

3. On `<server>`, as `<deploy-user>`, save the token in a file that only this account can read. Run
    this command on its own, then paste the token and press Enter:

    ```bash
    (umask 077 && mkdir -p ~/.config && read -rsp "Token: " t && echo "$t" > ~/.config/deploy-event-gh-token)
    ```

    Then load it at the top of `~/.bashrc`:

    ```bash
    sed -i '1i export GH_TOKEN="$(cat ~/.config/deploy-event-gh-token)"' ~/.bashrc
    ```

    It has to be at the top. Ubuntu's `.bashrc` stops early for a connection without a terminal,
    which is what a deploy is, so a line at the end is never reached.

4. Back in the account with `sudo`, check an image that CI has already published. `<image-tag>` and
    `<commit>` are both on the summary page of its deploy run. The command runs without a terminal,
    so it also tests that the token is loaded for a deploy:

    ```bash
    sudo -u <deploy-user> -H bash -c '. ~/.bashrc; gh attestation verify \
      oci://ghcr.io/pioneershub/conference-portal:<image-tag> \
      --repo PioneersHub/conference-portal \
      --signer-workflow PioneersHub/conference-portal/.github/workflows/deploy.yml \
      --source-digest <commit> --deny-self-hosted-runners \
      --bundle-from-oci && echo "Verified"'
    ```

    It must print `Verified`.

If a server has to deploy before this is set up, turn the check off there, and on again afterwards.
Each deploy then logs a warning. Reinstalling `deploy-event` turns the check on:

```bash
sudo sed -i 's/VERIFY_ATTESTATION:-true/VERIFY_ATTESTATION:-false/' /usr/local/bin/deploy-event
```

Enable immutable tags on the GHCR packages so published SHA tags cannot be overwritten.

______________________________________________________________________

## Adding a new target

!!! warning "Create the protected environment first"

    Create the protected GitHub Environment (step 5) before adding the domain to the allowlist. If a tag
    names an allowlisted target with no existing environment, GitHub creates an unprotected environment
    with no reviewer gate.

1. Run one-time setup steps 1 through 6 for the new domain.
2. Add the domain to `ALLOWED_TARGETS` in
    [`docker/deploy/deploy-event.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/deploy/deploy-event.sh).
3. Add the domain in three places inside
    [`.github/workflows/deploy.yml`](https://github.com/PioneersHub/conference-portal/blob/main/.github/workflows/deploy.yml):
    under `on.push.tags`, in the `ALLOWED` list of `setup`, and in the `workflow_dispatch`
    inputs.

## Host layout

Running one site per host is the simplest layout because each site keeps its own `.env`, volumes,
and `CONTAINER_PREFIX`. If you place two sites on one host, set a distinct `DJANGO_HOST_PORT`
(default `8000`) in the second site's `.env` and point its Nginx upstream to that port.

## Day-to-day deploys

1. Open a pull request and wait for `ci.yml` (`checks.yml`) to pass before merging to `main`.
2. Push a `<target>/<version>` tag or trigger the `deploy` workflow manually.
3. If the packages are private, wait until the build has finished, then
    [log in on the server](#public-or-private-packages).
4. Approve the pending deployment in the target GitHub Environment.
5. Read the deploy log to make sure that the health check passed.
6. If the packages are private, run `docker logout ghcr.io` on `<server>` as `<deploy-user>`.

Deploys to different targets run in parallel. Only one deploy per target runs at a time.

Old images stay on the server, so that an automatic rollback does not need the registry. To free
disk space, list them and remove the tags that no site uses:

```bash
docker image ls 'ghcr.io/pioneershub/conference-portal*'
docker image rm ghcr.io/pioneershub/conference-portal:<old-sha> ghcr.io/pioneershub/conference-portal-static:<old-sha>
```

Do not use `docker image prune` for this on a shared server: it deletes the untagged images of every
project on it.

## Rollback

If a new container fails its health check, `deploy-event` reverts `.env` to the previous SHA and
waits for the previous container to pass its health check.

Static files stay safe during rollback because `deploy-event` copies new content-hashed files into
the Nginx cache before starting the new container and deletes superseded files only after the new
container turns healthy.

If a healthy deploy introduces a bug, push a new tag pointing at the last known good commit:

```bash
git tag talks.pycon.de/2026.06.03-rollback <good-sha>
git push origin talks.pycon.de/2026.06.03-rollback
```

If you have direct SSH access with the deploy key, you can trigger the forced command directly:

```bash
ssh -i ci-<target> <user>@<host> "<good-sha>"
```

`<good-sha>` is the full commit SHA.

Neither way works for a commit whose `deploy.yml` still sends the first 12 characters of the SHA
(releases from before December 2026): a tag runs the workflow of the tagged commit, and
`deploy-event` refuses a short SHA. To go back that far, revert the faulty commits on `main` and
deploy the result.

Both ways of rolling back by hand download the images again, even if the server still has them. If
the packages are private, [log in](#public-or-private-packages) first and log out afterwards.

See [Operations](operations.md) for daily operational tasks.

### Rollback and migrations

A rollback restores the previous container image, not the previous database schema. The new
container applies database migrations before uvicorn starts. `deploy-event` never runs reverse
migrations automatically because reversing a migration can delete data or fail on custom SQL.

Write every migration so the previous release keeps working on the new schema:

- To drop or rename a column, remove code references in release 1 and drop the column in release 2.
- To add a required column, add a `db_default` or add it nullable first.

Before switching images, `deploy-event` runs `pg_dump` to
`~/<target>/db-backups/<timestamp>-before-<sha>-from-<previous-sha>.sql` and keeps the five newest
dumps. If the dump fails or the existing Postgres container is stopped, `deploy-event` stops before
changing the image. For a manual run, set `BACKUP_KEEP` to keep a different number of dumps.

A failed deploy rolls back the image but leaves the schema migrated. If you retry the same SHA, the
retry does not take a new dump. A new dump would hold the migrated schema, and enough retries would
prune the only dump from before the migration. The retry keeps the first dump, and that dump stays
the restore point.

The dumps leave out the rows of the session table, because each key in them is a working login.
Restoring one signs everyone out.

If a rollback lands on an incompatible schema, restore the pre-deploy dump as `<deploy-user>`:

```bash
cd ~/<target>
docker compose stop django
docker exec <prefix>-postgres sh -c \
  'dropdb -U "$POSTGRES_USER" --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
docker exec -i <prefix>-postgres sh -c \
  'psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 "$POSTGRES_DB"' < db-backups/<file>.sql
docker exec <prefix>-postgres bash /var/lib/postgres/initdb/10-app-role.sh
docker compose up -d django
```

The script makes the app's own account the owner of the new database. Leave it out on a server that
does not
[have this account yet](operations.md#move-an-older-server-to-its-own-database-account-and-a-redis-password).

Replace `<prefix>` with `CONTAINER_PREFIX` from `.env` and `<file>` with the dump filename for the
failed SHA. Do not restore unless required. Restoring deletes every question, rating, and login
written after the dump.

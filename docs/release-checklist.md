# Release checklist

Run these steps on the release pull request's head commit before merging it, and note the results in the pull request. If a step fails, fix it in a pull request of its own and start again.

"Our BookStack" is the BookStack the maintainers test against, and "the sandbox" a book in it kept for these checks. Use an API token of a service account set up as in the [deployment checklist](security.md#deployment-checklist), never an admin token.

## 1. CI and nightly

- [ ] The **CI** workflow is green: lint, types, unit and protocol tests, the tool reference, the lockfile check, `pip-audit` and the secret scan.
- [ ] The **Integration** workflow is green for every supported BookStack version, including its run of the README's `bookstack-mcp check`, and so are its other jobs, such as the Keycloak tests. The supported versions are the last three BookStack releases until v1.0 and the last two from then on; the matrix, `server.SUPPORTED_RELEASES`, the README and `AGENTS.md` name the same ones (`tests/unit/test_supported_versions.py` checks that).
- [ ] The **Nightly** workflow is green for every version in its matrix: its last scheduled run on main, and a manual run (`workflow_dispatch`) on the release pull request's branch, started after its last push, so that it runs the release commit (the run shows its commit).
- [ ] No issue "New BookStack release ...: add to the test matrix" is open, or the release notes say which BookStack release is not supported yet.

## 2. Dependency audit

From a clean checkout of the release commit:

```sh
uv lock --check
uv export --locked --format requirements-txt --no-hashes > /tmp/req.txt
uv run pip-audit -r /tmp/req.txt
```

- [ ] `uv lock --check` passes and `pip-audit` reports no known vulnerability. A finding without a fixed version is named in the release notes with why it does not apply, or blocks the release.

## 3. `bookstack-mcp check` against our BookStack

```sh
BOOKSTACK_URL=… BOOKSTACK_TOKEN_ID=… BOOKSTACK_TOKEN_SECRET=… \
  uvx --from git+https://github.com/nezhar/bookstack-mcp@<release commit> bookstack-mcp check
```

- [ ] It exits with 0 and prints our BookStack's version, the toolsets, read-only mode and the tools this configuration offers, with no unexpected warning.

## 4. Clients

Install the server from the release commit, as the README says, in:

- each stdio client the README documents;
- one MCP client over HTTP that signs in through our Keycloak realm, against a server run with `BOOKSTACK_MCP_TRANSPORT=http` behind TLS.

In each:

- [ ] The client lists the tools, and they match what `bookstack-mcp check` printed.
- [ ] One read: `read_page` of a page in the sandbox returns its text.
- [ ] One write: `append_to_page` (or `edit_page`) on a page in the sandbox succeeds, and the change shows in BookStack with a new revision.

Over HTTP also:

- [ ] A request without a token gets a 401 whose `WWW-Authenticate` header points at the server's resource metadata, and that metadata names our realm as the authorization server. `GET /health` answers `{"status": "ok"}`.
- [ ] Signing in shows Keycloak's sign-in page, and for a client that registered itself the consent screen.
- [ ] The server's log has one line for each tool call, naming the signed-in user's `sub` and the client's `azp`, and no token.

## 5. Read-only mode

- [ ] With `BOOKSTACK_MCP_READ_ONLY=true`, `bookstack-mcp check` and a stdio client list no write tool (no `create_page`, `edit_page`, `append_to_page`, `update_page`, `delete_item` or other tool that writes), and the read from step 4 still works.

## 6. Scope and deletes

In a stdio client from step 4, with `BOOKSTACK_MCP_TOOLSETS=core,structure` in its configuration:

- [ ] With a scope that has a `delete` entry for the sandbox, such as `BOOKSTACK_MCP_SCOPE=book:<sandbox id>=delete`, the client lists `delete_item`. A call on a page in the sandbox without `dry_run=false` and `confirm=true` only reports what would go.
- [ ] With a scope without a `delete` entry, such as `book:<sandbox id>=write`, the client does not list `delete_item`.

## 7. Changelog and documents

- [ ] The release pull request's changelog reads correctly: every change users notice is listed under the right heading, in words a user understands; breaking changes and changed defaults are marked; security fixes are named; nothing internal is listed as a feature.
- [ ] The README's supported BookStack versions, the [tool reference](tools.md) and the [security notes](security.md) match the release: each new tool or setting is in the README, and each new control is in the security notes with the test that proves it.

# bookstack-mcp

An MCP (Model Context Protocol) server for a self-hosted [BookStack](https://www.bookstackapp.com/) instance. It lets MCP clients such as Claude Desktop and Claude Code search, read and edit BookStack shelves, books, chapters and pages through the BookStack API, using one API token configured per server process.

What an assistant can do with it:

- **Find:** full-text search with BookStack's query syntax (tags, filters, scoped to a book or chapter), browse shelves, books and chapters, list tags and recently changed pages.
- **Read:** pages as markdown, as a heading outline or as their stored source, in chunks, by section, or grep for exact text. On BookStack 26.12, a page's saved revisions and the stored source of each.
- **Resources and prompts:** a page as markdown (`bookstack://page/{page_id}`), a book's table of contents (`bookstack://book/{book_id}`) and facts about the instance (`bookstack://instance`); prompts to draft a page, review a page, summarize a book and find stale pages.
- **Write:** create pages, change part of a page by exact find-and-replace, append to a page or a section, rename, move, retag or replace a page. Every edit can be previewed with a dry run, refuses to shrink a page by more than half unless told to, and re-reads the page to verify the write. Passing the `updated_at` from the read as `expected_updated_at` makes an edit refuse a page that changed since; this is a check before the write, not a lock, because BookStack has no conditional update.
- **Organise** (toolset `structure`, off by default): create books and chapters; rename, describe or retag books, chapters and shelves; move chapters between books; add, remove or reorder a shelf's books; send a page, chapter, book or shelf to BookStack's recycle bin where deletes are allowed. A delete call is a dry run by default, reporting what would go; it deletes only with both `dry_run=false` and `confirm=true`. A new book list for a shelf replaces only the books the API user can see; BookStack keeps the others on the shelf, after the new list. Adding or removing a few books reads the shelf and sends its whole new list; calls to this server wait for each other, but a change someone else makes to the shelf in between is undone. As with page edits, reading first is a check, not a lock, because BookStack has no conditional update.
- **Comment** (toolset `collab`, off by default): list a page's comment threads with the passages they quote, comment on a page or on a quoted passage, reply, and archive or unarchive threads.
- **Images** (toolset `files`, off by default): list a page's gallery images, look at one, upload one from base64, a data URL or a public URL, and rename an image or replace its file.

The [tool reference](docs/tools.md) lists every tool with its inputs. It is generated from the server, so it is always current.

Supported BookStack versions: 26.05, 26.09 and 26.12. Status: pre-release.

Contributors and coding agents: see [AGENTS.md](AGENTS.md) for the layout, commands and rules.

Threat model, controls and deployment checklist: [docs/security.md](docs/security.md).

Steps before each release: [docs/release-checklist.md](docs/release-checklist.md).

## Quick start

### 1. Prepare BookStack

The assistant acts as a BookStack user, so it sees and changes exactly what that user may. Give it a user of its own:

1. **Create a role** for the assistant (Settings, Roles, Create New Role) with:
   - "Access system API" (`access-api`), which every API call needs.
   - "Change page editor" (`editor-change`), so pages the assistant writes as markdown open in the markdown editor.
   - "Export content" (`content-export`), which the `export` tool needs, and so `read_page` and the page resource show HTML pages as markdown. Without it, those two return the stored HTML.
   - View permissions on the shelves, books, chapters and pages it may read.
   - On BookStack 26.12, "Revisions" View: All (`revision-view-all`), which `list_page_revisions` and `read_page_revision` need. BookStack 26.05 added it and gave it to every role that could view pages then; a role created since needs it set.
   - Create and update permissions only where it may write. Leave them out entirely for a read-only assistant. Grant the delete permissions only where it may delete with `delete_item` or move pages and chapters: BookStack checks `page-delete` and `chapter-delete` before a move. With `page-delete` the token can also delete a page's revisions through BookStack 26.12's API, which this server never does.
   - For the `collab` toolset's `add_comment`: "Comments: Create" (`comment-create-all`). Archiving and unarchiving threads also needs "Comments: Update" (`comment-update-own` for comments by this user, `comment-update-all` for everyone's).
   - For the `files` toolset's `upload_image`: "Images: Create" (`image-create-all`) and update permission on the page. `update_image` needs "Images: Update" (`image-update-own` or `image-update-all`), and from BookStack 26.12 update permission on the image's page.

   Asset permissions on the role apply everywhere; to limit the assistant to some books, grant them on those books' own permissions instead. [`BOOKSTACK_MCP_GRANT`](#limiting-the-server-with-a-grant) can narrow the server further, but it is an extra layer, not a replacement for these permissions.
2. **Create a user** for the assistant (Settings, Users, Add New User) and give it only that role.
3. **Create an API token** on that user: Settings, Users, the user, API Tokens, Create Token. BookStack shows the token secret only once; copy the token ID and the secret.

Never commit the token. Keep it in your MCP client's configuration, or in a git-ignored file that [`BOOKSTACK_MCP_ENV_FILE`](#configuration) names.

### 2. Run it

Until the first PyPI release, run it with [uv](https://docs.astral.sh/uv/) straight from the repository:

```sh
uvx --from git+https://github.com/nezhar/bookstack-mcp@v0.1.0 bookstack-mcp
```

The commands on this page use the `v0.1.0` tag. Until that tag exists, use `@main` in its place.

The server speaks MCP over stdio, so you normally let your MCP client start it, as below. It reads its settings from environment variables, and from a file in `.env` format only when `BOOKSTACK_MCP_ENV_FILE` names it (see [`.env.example`](.env.example)); a `.env` file in the working directory is not read on its own, and one that sets settings the environment leaves unset stops the server until you name it or remove them. To share one server among several people, run it over HTTP with sign-in instead: see [Serving over HTTP](#serving-over-http).

### 3. Add it to Claude Desktop

Edit `claude_desktop_config.json` (Settings, Developer, Edit Config; on macOS it is in `~/Library/Application Support/Claude/`, on Windows in `%APPDATA%\Claude\`) and restart Claude Desktop:

```json
{
  "mcpServers": {
    "bookstack": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/nezhar/bookstack-mcp@v0.1.0", "bookstack-mcp"],
      "env": {
        "BOOKSTACK_URL": "https://docs.example.com",
        "BOOKSTACK_TOKEN_ID": "…",
        "BOOKSTACK_TOKEN_SECRET": "…"
      }
    }
  }
}
```

If Claude Desktop cannot find `uvx`, put its full path in `command` (`which uvx` shows it).

### 4. Add it to Claude Code

```sh
claude mcp add bookstack \
  -e BOOKSTACK_URL=https://docs.example.com \
  -e BOOKSTACK_TOKEN_ID=… \
  -e BOOKSTACK_TOKEN_SECRET=… \
  -- uvx --from git+https://github.com/nezhar/bookstack-mcp@v0.1.0 bookstack-mcp
```

Keep the server name before the `-e` options (`-e` takes several values and would swallow it), and everything after `--` is the command that starts the server. The server is added for you in the current project; add `--scope user` before the name to use it in every project. Don't use `--scope project` with a token in the command: that scope writes `.mcp.json`, which is meant to be committed.

### 5. Check the connection

```sh
BOOKSTACK_URL=https://docs.example.com BOOKSTACK_TOKEN_ID=… BOOKSTACK_TOKEN_SECRET=… \
  uvx --from git+https://github.com/nezhar/bookstack-mcp@v0.1.0 bookstack-mcp check
```

`bookstack-mcp check` reads the same settings as the server (the environment, and the file `BOOKSTACK_MCP_ENV_FILE` names), calls BookStack and prints the env file it read (if any), the BookStack version, the toolsets, read-only mode and the tools this configuration offers. It exits with 0 when everything works, 1 when BookStack refused or could not be reached (with a hint), and 2 when the configuration is invalid.

## Configuration

All settings are environment variables, read under the names below only, in any letter case. Boolean values are `true` or `false`. A variable named after a setting alone, such as `PORT`, `HOST`, `URL`, `SCOPE`, `LOG_LEVEL` or `read_only`, sets nothing, in the environment or in an env file. Earlier versions took those names as well, so a hosting platform's `PORT` or another tool's `SCOPE` changed this server's settings.

The server reads settings from a file in `.env` format only when `BOOKSTACK_MCP_ENV_FILE` names it, never a `.env` file in the working directory on its own: an MCP client may start the server inside a project, and that project's `.env` must not turn off TLS checks, allow deletes or widen the grant. A variable set in the environment wins over the file's line for it, but one set to an empty value counts as unset, so the file's value applies; only an empty `BOOKSTACK_MCP_SCOPE` or `BOOKSTACK_MCP_GRANT` stops the server instead. A token and its `_FILE` form count as one, so either in the environment leaves both lines in the file unused. `BOOKSTACK_MCP_ENV_FILE` itself is read from the environment only. FastMCP, the framework the server is built on, would read `.env` in the working directory for its own `FASTMCP_` settings, so the server sets `FASTMCP_ENV_FILE` to the null device unless the environment sets it.

Earlier versions read `.env` in the working directory on their own. So that settings kept there, such as a grant or read-only mode, are never dropped without notice, the server and `bookstack-mcp check` refuse to start (exit 2) while `BOOKSTACK_MCP_ENV_FILE` is unset and that `.env` sets one of the variables below, in any letter case, that the environment leaves unset or empty. A line under a setting's name alone, such as `read_only=true` or `PORT=3000`, which earlier versions took from it as well, does not stop the server: such names are common in a project's `.env`, and none of them sets anything now. Only its variable names are looked at, never its values; the message names the file and those settings. Set `BOOKSTACK_MCP_ENV_FILE` to the file's absolute path to use it, set it to the null device (`/dev/null`, or `nul` on Windows) to read no env file at all, or remove those lines. A `.env` without such lines changes nothing, nor does one that cannot be read (`check` notes it): for example, one holding another tool's `BOOKSTACK_URL` and token while the environment sets the server's. A `.env` that is a named pipe stops the server unread, since reading it could block or use it up; one that is a directory, device or socket, such as a link to `/dev/null`, is ignored, as earlier versions ignored it.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BOOKSTACK_URL` | required | Base URL of the BookStack instance, such as `https://docs.example.com`, without `/api`. |
| `BOOKSTACK_TOKEN_ID` | required | ID of the API token. |
| `BOOKSTACK_TOKEN_SECRET` | required | Secret of the API token. |
| `BOOKSTACK_TOKEN_ID_FILE` | unset | Path of a file holding the token ID (for Docker secrets), instead of `BOOKSTACK_TOKEN_ID`. Set one or the other. |
| `BOOKSTACK_TOKEN_SECRET_FILE` | unset | Path of a file holding the token secret, instead of `BOOKSTACK_TOKEN_SECRET`. Set one or the other. |
| `BOOKSTACK_MCP_ENV_FILE` | unset | Path of a file of settings in `.env` format, such as a copy of [`.env.example`](.env.example): a regular file, or a named pipe, which is read once. A leading `~` stands for your home directory. Use an absolute path: a relative one, such as `.env`, is resolved against the working directory, which the MCP client picks, so it reads whatever file of that name the project there holds, the very file the server otherwise leaves alone. The null device (`/dev/null`, or `nul` on Windows) reads no file. Unset: no file is read, and a `.env` in the working directory that sets settings the environment leaves unset stops the server (see above). Set to a file that is missing or not readable UTF-8 text, or set but empty, the server stops at startup, naming the path. |
| `BOOKSTACK_MCP_TOOLSETS` | `core` | Comma-separated toolsets to enable: `core`, `structure`, `collab`, `files`, `admin`. The tool reference shows each tool's toolset. |
| `BOOKSTACK_MCP_READ_ONLY` | `false` | `true` hides every tool that changes BookStack, whatever the token may do. |
| `BOOKSTACK_MCP_ALLOW_DELETE` | `false` | Without `BOOKSTACK_MCP_SCOPE` or `BOOKSTACK_MCP_GRANT`, `true` shows the destructive tool `delete_item`; it stays hidden otherwise, and always in read-only mode. With either, its entries with `d` (`delete`) decide instead and this setting changes nothing; the server and `bookstack-mcp check` then warn that it is set. |
| `BOOKSTACK_MCP_SCOPE` | unset | Shorthand for the shelf and book entries of `BOOKSTACK_MCP_GRANT`: comma-separated `shelf:<id>=<mode>` and `book:<id>=<mode>` entries, such as `shelf:3=read,book:12=write`, where `read` is `r`, `write` is `rcu` and `delete` is `rcud`. Set this or `BOOKSTACK_MCP_GRANT`, not both. Unset: everything the API user may reach; set but empty stops the server at startup. See [Limiting the server with a grant](#limiting-the-server-with-a-grant). |
| `BOOKSTACK_MCP_GRANT` | unset | Limits the server to some shelves, books, chapters and pages, with rights `r` (read), `c` (create inside), `u` (update) and `d` (delete): comma-separated `<kind>:<id>=<rights>` entries, such as `shelf:3=rcud,book:12=r,page:42=`; empty rights hide the item, and the most specific entry decides (page, then chapter, then book, then its shelves). Set this or `BOOKSTACK_MCP_SCOPE`, not both: `BOOKSTACK_MCP_SCOPE` is a shorthand for its shelf and book entries (`read` is `r`, `write` is `rcu`, `delete` is `rcud`). Unset: everything the API user may reach; set but empty stops the server at startup. See [Limiting the server with a grant](#limiting-the-server-with-a-grant). |
| `BOOKSTACK_MCP_REQUESTS_PER_MINUTE` | `150` | Most API requests the server sends in any 60 seconds (1 to 10000); up to 10 of them may go at once. Keep it under BookStack's `API_REQUESTS_PER_MIN` (default 180), which counts per user. |
| `BOOKSTACK_MCP_TIMEOUT_SECONDS` | `30` | Timeout of one API request, in seconds (1 to 600). Retries of a failed request stop 30 seconds after it was first sent, so with the default a request that timed out is not sent again. |
| `BOOKSTACK_MCP_MAX_READ_CHARS` | `20000` | Characters `read_page` returns per call unless the model passes `max_chars` (1000 to 200000, used up to 100000); longer pages come in chunks. |
| `BOOKSTACK_MCP_MAX_UPLOAD_BYTES` | `10000000` | Largest file `add_attachment`, `upload_image` or `update_image` uploads, in bytes (1 to 1000000000); a larger file is refused before anything is sent. BookStack has its own limit, `FILE_UPLOAD_SIZE_LIMIT` (in MB, default 50). Over HTTP, the file comes base64-encoded in JSON, 4/3 of its size: a proxy's body limit must fit that, as the 15 MB of `deploy/Caddyfile` fits 10 MB. |
| `BOOKSTACK_MCP_MAX_BINARY_BYTES` | `10485760` | Largest PDF `export` returns, in bytes (1 to 104857600); a larger one fails with a link to download it in BookStack. |
| `BOOKSTACK_MCP_MAX_JSON_BYTES` | `67108864` | Largest JSON answer read from BookStack that holds a page or an item's whole contents, in bytes (1048576 to 1073741824); a larger one is refused before it is read in full. Those are the answers to reading a page or revision and to creating or updating a page, which hold the page's content three times, its HTML with every page its include tags name, so they can be far larger than the page, and to reading a book, chapter or shelf, whose contents BookStack does not page. Every other JSON answer, such as a list page, search results or `/api/system`, holds neither and is read up to 8 MiB (or this value, if lower), since parsing many small objects takes far more memory than their bytes. The limit is on bytes read, not memory: parsing a page's answer takes about twice its size, a list's many times more. |
| `BOOKSTACK_MCP_URL_FETCH` | `true` | `false` stops the server from fetching images from URLs. It fetches only `http` and `https` URLs on port 80 or 443 whose host resolves to public addresses only: never loopback, private or link-local ones (such as cloud metadata at `169.254.169.254`) or other internal ranges. It connects to the address it checked, follows at most 3 redirects, each checked the same way and none from `https` to `http`, ignores `HTTP_PROXY` and `HTTPS_PROXY`, and takes JPEG, PNG, GIF, WebP and AVIF images only, judged by their content. Certificates are checked against the system's CAs, or those named by `SSL_CERT_FILE` or `SSL_CERT_DIR` when set; `BOOKSTACK_MCP_VERIFY_TLS` and `BOOKSTACK_MCP_CA_BUNDLE` apply to BookStack only. |
| `BOOKSTACK_MCP_VERIFY_TLS` | `true` | `false` skips TLS certificate checks, unless `BOOKSTACK_MCP_CA_BUNDLE` is set. Prefer `BOOKSTACK_MCP_CA_BUNDLE` for a private CA. |
| `BOOKSTACK_MCP_CA_BUNDLE` | unset | Path of a PEM file with the CA certificates to trust for BookStack, or of a directory of CA certificates named by subject hash (as `openssl rehash` names them). When set, certificates are always checked against it, whatever `BOOKSTACK_MCP_VERIFY_TLS` says. |
| `BOOKSTACK_MCP_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Logs are JSON lines on stderr and never contain page content or secrets. |
| `BOOKSTACK_MCP_TRANSPORT` | `stdio` | `stdio`, or `http` for streamable HTTP with OAuth (see [Serving over HTTP](#serving-over-http)). With `http` the server refuses to start without `BOOKSTACK_MCP_PUBLIC_URL` and either `BOOKSTACK_MCP_DB_PATH` (built-in sign-in) or `BOOKSTACK_MCP_OAUTH_ISSUER` (Keycloak); there is no HTTP mode without sign-in. |
| `BOOKSTACK_MCP_HOST` | `127.0.0.1` | Address the HTTP transport listens on; `0.0.0.0` for every interface, as in a container. |
| `BOOKSTACK_MCP_PORT` | `8000` | Port the HTTP transport listens on (1 to 65535). |
| `BOOKSTACK_MCP_PUBLIC_URL` | unset | The HTTP transport's public base URL, as clients reach it, without a path, such as `https://mcp.example.com`. MCP is served at `/mcp` under it. It names the server in the OAuth metadata, is the default token audience, and its host is allowed in the `Host` header. The web UI and the built-in sign-in work under this URL only. `https://` is required unless the host is `localhost`, a name under `.localhost`, in `127.0.0.0/8` or `::1`. |
| `BOOKSTACK_MCP_OAUTH_ISSUER` | unset | Unset, the server signs people in itself, with the accounts in `BOOKSTACK_MCP_DB_PATH`. Set, people sign in through Keycloak instead and the built-in sign-in is off: the Keycloak realm URL, such as `https://keycloak.example.com/realms/example`, exactly as the realm's tokens name it in `iss`. The server checks tokens against the realm's keys at `/protocol/openid-connect/certs` under it. `https://` is required unless the host is `localhost`, in `127.0.0.0/8` or `::1`: over plain HTTP, whoever is on the path could hand the server keys of their own and sign tokens for any user. |
| `BOOKSTACK_MCP_OAUTH_AUDIENCE` | the public URL | The audience (`aud`) every Keycloak access token must carry. Refused without `BOOKSTACK_MCP_OAUTH_ISSUER`. |
| `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES` | unset | Comma-separated scopes every Keycloak access token needs, besides `openid`. Refused without `BOOKSTACK_MCP_OAUTH_ISSUER`. |
| `BOOKSTACK_MCP_ALLOWED_HOSTS` | unset | Comma-separated host names, besides the public URL's, that requests may name in their `Host` header, such as the name a health check or a proxy uses. A `*` may only stand for the whole first label before at least two more: `*.internal.example` allows every subdomain of `internal.example`. `localhost`, `127.0.0.1`, `::1` and the address a request came in on are always allowed. |
| `BOOKSTACK_MCP_DB_PATH` | unset | Absolute path of the SQLite file for accounts, allowances, grants, sessions and the audit log, on a local filesystem. With `BOOKSTACK_MCP_TRANSPORT=http` it turns on the web UI at `/admin`, grant tokens and, unless `BOOKSTACK_MCP_OAUTH_ISSUER` is set, the built-in OAuth sign-in; over stdio it is ignored with a warning. The admin commands need it. |
| `BOOKSTACK_MCP_UI_SESSION_MINUTES` | `480` | How long a UI sign-in lasts, in minutes (5 to 1440). |

Tools that need a newer BookStack than the connected one are hidden automatically; `bookstack-mcp check` shows what is left. At startup the server waits at most 5 seconds in all for BookStack's version and the shelves in `BOOKSTACK_MCP_GRANT` or `BOOKSTACK_MCP_SCOPE`, so that a BookStack that does not answer cannot hold up the MCP client; it then starts anyway and assumes BookStack 26.05, so what needs a newer release, such as a `changelog` or a search in one book or chapter, is off until BookStack answers. It keeps asking in the background for up to a minute, also while BookStack cannot be reached yet; once BookStack answers, the server works with the real version and tells the MCP client that its list of tools changed (the 2026-07-28 protocol delivers that notice over `subscriptions/listen`, which the server does not offer yet, so clients on that protocol see the change when they next list the tools). Should BookStack not answer within that minute either, the server keeps 26.05 until it is restarted. A shelf not read by then covers no books until a later check reads it.

### Limiting the server with a grant

`BOOKSTACK_MCP_GRANT` lists the shelves, books, chapters and pages the server may reach by id, each with its rights, letters from `r`, `c`, `u` and `d` in any order:

```sh
BOOKSTACK_MCP_GRANT=shelf:3=rcud,book:12=r,chapter:7=rcu,page:42=
```

| Right | shelf | book | chapter | page |
| --- | --- | --- | --- | --- |
| `r` | see the shelf; its books get its rights | see the book and its contents | see the chapter and its pages | see the page, its comments, attachments, images and revisions |
| `c` | create books on it (`create_book`, `BOOKSTACK_MCP_GRANT` only) | create chapters and pages in it | create pages in it | refused at startup |
| `u` | rename, edit, change its list of books | edit the book | edit the chapter | edit content, name and tags; add comments, attachments and images |
| `d` | delete the shelf | delete the book and its contents | delete the chapter and its pages | delete the page |

`c`, `u` and `d` each imply `r`. Empty rights (`page:42=`) hide the item, and whatever inside it has no more specific entry of its own: a carve-out inside a book or chapter the grant otherwise allows. An entry inside still decides for its item: with `book:5=,page:42=r` page 42 is readable while the rest of book 5 is hidden.

`BOOKSTACK_MCP_SCOPE` is a shorthand for shelf and book entries, each `read` (`r`), `write` (`rcu`) or `delete` (`rcud`), such as `BOOKSTACK_MCP_SCOPE=shelf:3=read,book:12=write,book:14=delete`. Set one of the two, not both: with both the server stops at startup. Everything below holds for either; error messages name the variable in use and suggest entries in its form.

While `BOOKSTACK_MCP_SCOPE` is set, `create_book` stays hidden, as it always was under that variable: the `c` in a shelf's `write` and `delete` modes lets pages and chapters be created in the shelf's books, not books on the shelf. Creating books on a shelf needs `BOOKSTACK_MCP_GRANT` with `c` on it, such as `shelf:3=rcu`.

Ids are in the BookStack API's answers (`GET /api/shelves`, `GET /api/books`, `GET /api/chapters`, `GET /api/pages`) and in the results of `browse` and `search`.

- The most specific entry decides, and nothing else counts: for a page its own entry, else its chapter's entry, else its book's entry, else the shelf entries holding its book; for a chapter its own entry, else its book's, else the shelves'; for a book its own entry, else the shelves'. A book on several listed shelves gets the union of their rights. A shelf itself is only shown when it has its own entry with `r`. New items have no entry of their own, so they get the rights of where they were created.
- So an entry narrows as well as widens: `page:42=r` in a `rcud` book keeps that page from being edited or deleted, and `chapter:7=rcu` lets pages be created in that chapter of a read-only book.
- An empty shelf entry (`shelf:3=`) never hides that shelf's books: shelf entries combine by union, so a book on another listed shelf keeps that shelf's rights. On no other listed shelf, and without its own entry, the book is outside the grant anyway. Hide a book with `book:<id>=`.
- A shelf entry covers the books on the shelf. The server reads the shelf at startup and again every five minutes, so a book added to the shelf is covered within about five minutes. A shelf the server cannot read covers no books until it can read it, and `bookstack-mcp check` fails.
- Attachments, comments, images and revisions belong to their page.
- `BOOKSTACK_MCP_READ_ONLY=true` keeps only `r` in every entry.
- An invalid entry stops the server at startup with a message naming the entry's position, as do `c` on a page and two entries for the same item. So does a set but empty value, such as `BOOKSTACK_MCP_GRANT=${VAR}` in a Compose file with `VAR` unset: unset the variable for no limit. The startup log line and the `bookstack://instance` resource show the entries as ids and rights only. Every client of the server can read that resource, so it learns the ids of the items with an entry, carve-outs (empty rights) included, though nothing else about them.

What a client of the server sees:

- Nothing outside the grant: `search`, `browse` and `recent_changes` leave it out, and reading an item outside it by id fails exactly like reading a missing item.
- A page or chapter granted by its own entry in a book the grant does not read is reached by its id (`read_page`, `browse` with `chapter_id`, `search` with `chapter_id` for a granted chapter) and found by `search` and `recent_changes` without `book_id`. With that book's `book_id`, `search` fails as for a missing book and `recent_changes` lists nothing, as for any book outside the grant: restrictive by design, since the book itself stays hidden.
- A page or chapter granted by its own entry does not reveal a book or chapter around it that the grant hides: `search` leaves that parent out of the result, name and all, and gives a page its permanent link (`/link/<id>`) in place of a URL holding the book's slug; a chapter's link, which holds its book's slug, is left out (`browse`, `delete_item`, `export`, `update_item`), and `delete_item` leaves out the hidden book.
- Editing a page needs `u` on it; creating one needs `c` on the book, or on the chapter when one is given; changing a book or chapter needs `u` on it, creating a chapter `c` on its book. A write lacking its right fails before anything is written, with an error naming the missing right and an entry that would give it.
- Moving a page or chapter (also a page into another chapter of the same book) needs `u` on the item and `c` at the destination: the chapter, else the book. Naming the book and chapter the item is in already is no move and needs no `c`. A chapter moving to another book takes its pages along, so each page inside with an entry of its own needs `u` there too; a page that entry hides (empty rights) blocks the move as well, and the refusal does not name it.
- Changing a shelf needs `u` on that shelf's own entry, and every book that leaves the shelf needs `u`. A book on a shelf entry gets that entry's rights, so every book that joins the shelf needs `u` and, unless a book entry decides for it, the shelf entry's rights already: a `rcu` book cannot join a `rcud` shelf. The server reads the shelf again right after the change.
- `create_book` needs a `shelf_id` while `BOOKSTACK_MCP_GRANT` is set, with `c` on that shelf (under `BOOKSTACK_MCP_SCOPE` it is hidden): the new book goes onto the shelf, so it is inside the grant from the start. If putting the book on the shelf fails, the book stays and the result says so. `c` on a shelf allows only that; changing the shelf with `update_item` still needs `u`.
- No write by this server makes the grant allow more on an item than it did: a book, page or chapter cannot gain a right by joining a shelf or by moving into another book or chapter. Both checks read the shelf entries again first, so they never decide on lists up to five minutes old. A refused move suggests an entry on the item itself, which travels with it. Copying content there (reading it and creating a new page or chapter) needs only `c`.
- Deleting with `delete_item` (toolset `structure`) needs `d` on the item: for a page or chapter as the entries above decide, for a book its own entry or its shelves', for a shelf that shelf's own entry. Deleting a book or chapter also needs `d` on every chapter and page inside it that has an entry of its own (or, for a page, its chapter's), the items that entry hides (empty rights) included: a hidden item blocks the delete, and the refusal says only that the book or chapter holds an item the grant hides, without its name or id. BookStack also deletes the items the API user cannot see, which the dry run says. A shelf's dry run lists and counts only the books the grant shows; the others stay on BookStack as well. Outside the grant the item looks missing; without `d` the delete fails before anything is sent, in the dry run too. Without any entry with `d` the tool is hidden, whatever `BOOKSTACK_MCP_ALLOW_DELETE` says. A delete, as opposed to its dry run, first reads again the shelf entries with `d` the book is on, so a book just taken off such a shelf is not deleted through it; an item with its own entry, a page in a chapter with one, an item in a book with one, or a shelf, needs no read. A deleted shelf's books stay in BookStack, but its entry covers no books from then on, so they stay in the grant only through other entries; remove the entry from the setting, or the server logs that it cannot read the shelf.
- Without any entry holding `c` or `u` the tools that create or update are hidden, as in read-only mode; `delete_item` follows the entries with `d` alone, so `book:5=rd` lists it and no other write tool. `list_tags` is hidden while a grant is set, because it counts tags across the whole instance.
- Page includes (`{{@<page id>}}`) stay as written: `read_page` and the page resource return the stored source or BookStack's markdown export, which keep the include tags, never the rendered page, so an include cannot pull in a page from outside the grant.
- `list_page_revisions` and `read_page_revision` need `r` on the page. A page's revisions move with it, so a page moved into the grant brings the revisions saved while it was outside; this server itself cannot move a page in from outside the grant.
- `list_images` and `read_image` need `r` on the image's page, `upload_image` and `update_image` need `u`; an image of a page outside the grant looks missing.
- `list_comments` needs `r` on the page, `add_comment` (archiving too) needs `u`. Comment quotes come only from the page's own text. On a page with an include tag they come from its stored source alone, and a new comment can only quote text above the first include, outside the paragraph holding it, in content BookStack shows unchanged: paragraphs, headings, lists, tables, links and inline code, but not buttons, form fields, scripts or `javascript:` links. A page whose stored source shows `{{@`, also with only markup (including a lone `</` or `<?`, which libxml2 up to 2.13 drops) or character references between its characters, or has a `<meta>` with `charset`, which BookStack may read as an include or read in another encoding, is treated as possibly including other pages: unless it has an include tag, only its title can be quoted. Braces without an `@` after them, as in `{{ name }}`, do not count. `list_comments` reports an anchor whose text changed as missing, so that its status tells nothing about included text, with one exception: a comment anchored to included text resolves again if someone who can edit the page recreates that exact text under the same element id.
- `export` exports a chapter or book only as HTML. Its plain-text, PDF and markdown exports do not show which pages they hold, so a page moved into the chapter or book and out again, or hidden from the API user and shown again, within the seconds BookStack takes to make the export would go unchecked, from a book outside the grant too; they are refused. Export the chapter or book as HTML, or its pages one at a time, in any format.
- While the grant has chapter or page entries, `export` also refuses a chapter or book export holding a chapter or page the grant hides, since BookStack exports everything the API user may see. The refusal says only that the chapter or book holds an item the grant hides, without its name or id.
- `export` renders page includes in its HTML, plain-text and PDF formats. For those, the server first reads every page of the exported page, chapter or book, in any chapter, and refuses the export when one of them may contain an include at all: when its stored content has `{{`, two braces with only markup (including a lone `</` or `<?`, which libxml2 up to 2.13 drops) or character references between them, or a `<meta` tag and the word `charset`, which could switch the encoding it is read in. HTML and PDF exports also embed the images they show, whichever page they belong to, so for those each image from BookStack's storage must belong to a page inside the grant, also when its path is spelled with CSS escapes, and any other path into that storage, such as `uploads/./images/...`, refuses the export. After the export the server lists those pages again and throws the export away if any of them changed meanwhile; since BookStack's change times count whole seconds, a page that changed within two seconds of the time on BookStack's answer (its `Date` header, which must be there) is refused right away. The lists cannot show a page that is moved into the chapter or book and out again, or hidden from the API user and shown again, meanwhile, but the HTML export of a chapter or book shows the id of each page and chapter in it, and one showing a page or chapter the server did not check is thrown away. The markdown export of a page is not checked; it keeps the tags as written. The later chunks of a long text export (`offset` above 0) come from the export the first call made and checked, without a second check, while the item, and each page an image in it belongs to, is still in the grant and BookStack lists the item, its pages and its chapters as before, each list in one answer of up to 500; otherwise the server makes and checks a new export.
- BookStack puts the custom HTML head content from its settings (Settings, Customization) into HTML and PDF exports as it is; `export` does not check it.
- With a grant set, do not turn on BookStack's `ALLOW_UNTRUSTED_SERVER_FETCHING`: the PDF engine then fetches images from absolute URLs on other hosts and follows their redirects, which can lead to an image of a page outside the grant.
- `search` reads up to 500 of BookStack's results per call to fill the requested count; its `total` counts the results inside the grant found so far; no tool returns a total BookStack gives for a whole list or search while a grant is set. `browse`, `recent_changes` and `list_images` read up to 5000 items of a list and filter them. `list_images` without `page_id` reads the pages of each book in the grant, newest first (the pages of the whole instance when the grant has more than 10 books), then the images. When a list holds more than 5000 items, a note in the answer says what was left unchecked and how to narrow the request. A search with `book_id` or `chapter_id` inside the grant pages through BookStack's results as without a grant, unless the grant has chapter or page entries: then its results are filtered too.
- With chapter or page entries, `list_images` without `page_id` reads the pages of the whole instance, whatever the number of books, since a page may be granted on its own entry in a book the grant does not otherwise reach; such a page's images are found only through that bounded scan. `list_images` with `page_id` finds them directly. And while chapter entries exist, a page row or search hit that does not say which chapter it is in (no `chapter_id`) is left out, unless the page has its own entry, as the server cannot tell which entry decides for it without reading it.
- The 500 results a `search` without `book_id` or `chapter_id` reads are BookStack's first across the whole instance, so which results inside the grant it shows, and whether that note appears, also depend on how many matches lie outside the grant: a query tuned to land near that limit tells a little about them. Searching each book with `book_id` (BookStack 26.09 and later) avoids that, as its results come from that book alone; for a query of several words, BookStack still weighs each word by how often it occurs across the whole instance, so their order can depend on pages outside the grant.
- In the same way, the 5000 images `list_images` without `page_id` reads are BookStack's newest across the whole instance (with `name_contains`, the newest whose name matches), and so are the 5000 pages it reads for a grant of more than 10 books or with chapter or page entries. Which images inside the grant it shows, and whether its note appears, depend on how many images or pages lie outside the grant, so a `name_contains` tuned to land near that limit tells a little about them. `list_images` with `page_id` avoids that.

The grant is a second limit inside this server, on top of BookStack's permissions, not instead of them. Still give the API user only the permissions it needs (see [Prepare BookStack](#1-prepare-bookstack)): the token can reach everything its user can, whatever this setting says.

## Serving over HTTP

Over stdio each user runs a server of their own. Over HTTP one server serves everyone who may sign in, at `{BOOKSTACK_MCP_PUBLIC_URL}/mcp` (streamable HTTP, stateless). MCP clients sign people in with OAuth, in one of two ways:

- **Built in (the default).** People sign in with an account of this server, made in its web UI, and choose which of their [grants](#accounts-grants-and-grant-tokens) the client may use. It needs only `BOOKSTACK_MCP_DB_PATH`. See [How the built-in sign-in works](#how-the-built-in-sign-in-works).
- **Keycloak.** With `BOOKSTACK_MCP_OAUTH_ISSUER` set, clients send people to that Keycloak realm; the server only checks the access tokens Keycloak gives them, and never issues any itself. Everyone who can sign in to the realm gets all the server allows. See [Set up the Keycloak realm](#set-up-the-keycloak-realm).

### Run it

```sh
BOOKSTACK_URL=https://docs.example.com BOOKSTACK_TOKEN_ID=… BOOKSTACK_TOKEN_SECRET=… \
BOOKSTACK_MCP_TRANSPORT=http \
BOOKSTACK_MCP_PUBLIC_URL=https://mcp.example.com \
BOOKSTACK_MCP_DB_PATH=/var/lib/bookstack-mcp/store.sqlite3 \
  uvx --from git+https://github.com/nezhar/bookstack-mcp@v0.1.0 bookstack-mcp
```

Create the first admin as described in [Accounts, grants and grant tokens](#accounts-grants-and-grant-tokens). For sign-in through Keycloak, add `BOOKSTACK_MCP_OAUTH_ISSUER=https://keycloak.example.com/realms/example`. To run it in Docker instead, see [Deploy with Docker](#deploy-with-docker).

The server speaks plain HTTP on `BOOKSTACK_MCP_HOST` and `BOOKSTACK_MCP_PORT` (`127.0.0.1:8000`). Put a reverse proxy in front of it that terminates TLS for the public URL and passes the `Host` header on, or name the host the proxy sends in `BOOKSTACK_MCP_ALLOWED_HOSTS`. Serve it at the root of a host name of its own: the OAuth metadata lives at `/.well-known/oauth-protected-resource/mcp` on that host. The server trusts `X-Forwarded-Proto` and `X-Forwarded-For` only from the addresses in `FORWARDED_ALLOW_IPS` (uvicorn's setting, `127.0.0.1,::1` by default); when the proxy runs elsewhere, set it to the proxy's address. Otherwise the one redirect the server sends, from `/mcp/` to `/mcp` (307), points at `http://`; clients should use the URL without a trailing slash either way.

`GET /health` answers without a token: `200 {"status": "ok"}` when BookStack answered `/api/system` at the last check, `503 {"status": "unavailable"}` otherwise. It asks BookStack at most once every 10 seconds, however often it is called, and says nothing else. Those requests count towards BookStack's `API_REQUESTS_PER_MIN` for the token's user, but not towards `BOOKSTACK_MCP_REQUESTS_PER_MINUTE`.

In your MCP client, add the server by its URL, such as `https://mcp.example.com/mcp`. A client without a token gets a 401 pointing at the server's metadata, which names where to sign in (this server, or the Keycloak realm); the client registers itself there (or, with Keycloak, uses a client you created for it), signs the user in and retries with the token.

### How the built-in sign-in works

1. Add the server to the client by its URL alone, for example `claude mcp add --transport http bookstack https://mcp.example.com/mcp`, and start signing in (in Claude Code: `/mcp`, then Authenticate).
2. The browser opens the server's own sign-in page. Sign in with your `/admin` account, pick one of your grants and approve.
3. The browser goes back to the client, which is now connected. If the client runs in a container, that last page does not load: copy its address from the address bar into the client, which asks for it.

The client gets an access token for an hour and renews it by itself, so nobody issues or copies tokens. A connection ends when you disconnect the client on the grant's page (under "Connected clients"), revoke the grant, or leave the client unused for 30 days; a disabled account's connections stop at once. What the client may do follows the grant: an edit applies at its next request.

Clients may send people back only to a program on their own computer (`http://localhost` or `http://127.0.0.1`) or to an `https://` address, and must use PKCE (`S256`). For a client without OAuth, issue a grant token by hand.

### Set up the Keycloak realm

1. **Audience.** Create a client scope (Client scopes, Create client scope), such as `bookstack-mcp`, of type Default, protocol OpenID Connect, with "Include in token scope" on. On its Mappers tab add a mapper "By configuration", "Audience", with "Included Custom Audience" set to the public URL (or to `BOOKSTACK_MCP_OAUTH_AUDIENCE`) and "Add to access token" on. As a realm default scope it is added to every client, including clients that register themselves; to add it to some clients only, give it type Optional, add it to those clients and set `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES=bookstack-mcp`, so that clients ask for it. Tokens without the audience are refused: a token Keycloak issued for another application cannot be used here.
2. **`openid` and `sub`.** Clients ask for the `openid` scope, which the server requires. It does not bring the user: in Keycloak 26 the realm's built-in `basic` client scope adds `sub` to access tokens. Keep `basic` as a default scope; the server refuses tokens without `sub`.
3. **Clients.** MCP clients that register themselves need Keycloak 26.6 or later (dynamic client registration with the fix for MCP clients). Under Clients, Client registration, the anonymous access policies decide who may register: "Trusted Hosts" lists the hosts registration requests may come from and the redirect URIs clients may use, and "Allowed Client Scopes" must allow the audience scope when it is not a realm default. Keep the "Consent Required" policy, so that each user confirms a self-registered client before it gets a token, and narrow "Trusted Hosts" to the hosts and redirect URIs of the clients you expect: with the audience scope as a realm default, any client that registers itself gets tokens for the server, and with them the shared BookStack account, once one user consents. Without dynamic registration, create an OpenID Connect client for each MCP client that lets you enter a client id, with the standard flow and the client's redirect URI.
4. **Users.** Every user who can sign in to the realm through one of those clients can use the server. Use a realm of its own for the server, or restrict sign-in for its clients in Keycloak, to narrow that.

### Local Docker testing

The root [`compose.yaml`](compose.yaml) builds and starts one container that serves MCP, the
web UI and the sign-in. You only need an **existing BookStack instance** and its API
credentials; no Keycloak, Caddy or database setup is needed.

Requires Docker Compose 2.24.0 or later. **Local testing only:** the stack uses plain HTTP. Do
not expose it or use it as a shared deployment, and prefer a restricted BookStack account or
set `BOOKSTACK_MCP_READ_ONLY=true` in `.env`.

1. Export `BOOKSTACK_URL`, `BOOKSTACK_TOKEN_ID` and `BOOKSTACK_TOKEN_SECRET` for your existing
   instance, or copy [`deploy/local/.env.example`](deploy/local/.env.example) to `.env`
   in the repository root (git-ignored) and fill in those values.
2. From the repository root, start the stack and create the first admin (the password comes
   from a prompt):

   ```sh
   docker compose up --build -d
   docker compose run --rm bookstack-mcp admin create --username alice
   ```

3. Open `http://bookstack-mcp.localhost:8000/admin`, sign in, and create a grant with at least
   one item. Browsers take every name under `.localhost` for your own machine, so there is no
   hosts file to edit. `http://localhost:8000` serves the same pages but refuses their forms:
   use the first address.
4. Add `http://bookstack-mcp.localhost:8000/mcp` to your MCP client and sign in from it, for
   example with `claude mcp add --transport http bookstack http://bookstack-mcp.localhost:8000/mcp`
   and then `/mcp` in Claude Code. If your client cannot resolve the name, add
   `127.0.0.1 bookstack-mcp.localhost` to `/etc/hosts`.

Accounts, grants and connections stay in the `store` volume; `docker compose down -v` deletes
them.

Check the server with `docker compose ps` and `curl --fail http://localhost:8000/health`,
inspect logs with `docker compose logs`, and test the BookStack credentials with
`docker compose run --rm bookstack-mcp check`. `/health` checks BookStack, not the sign-in.
Stop the stack with `docker compose down`. After changing exported settings or `.env`, run
`docker compose up -d` again.

For the three BookStack settings, `BOOKSTACK_MCP_PUBLIC_URL` and `BOOKSTACK_MCP_TOOLSETS`, exports
take precedence over `.env`. Creating chapters and books needs
`BOOKSTACK_MCP_TOOLSETS=core,structure`. Compose passes additional `.env` settings into the container; to pass another exported
setting, add an explicit mapping under its `environment`. A `BOOKSTACK_MCP_OAUTH_ISSUER` left in
`.env` turns the built-in sign-in off, so remove it. The server does not read the host's `.env`
file itself.

Only port 8000 is published, on the host's loopback. BookStack must be reachable from the
container: `localhost` there means the container, not your host. For public HTTPS deployment and
file-based token secrets, use the example below instead.

#### Attach to VibePod's network

[`compose.vibepod.yaml`](compose.vibepod.yaml) is an optional override that joins the server to
an existing external Docker network, so agents in VibePod containers reach it. VibePod must run
on the same Docker engine and be attached to that network.

| Compose variable | Default | Meaning |
| --- | --- | --- |
| `VIBEPOD_NETWORK` | `vibepod-network` | Existing Docker network to join. Set in the shell or root `.env`; this is not an MCP server setting. |

Check the actual network name with `docker network ls`. For the default `vibepod-network`,
run from the repository root, with your BookStack credentials already configured:

```sh
docker compose -f compose.yaml -f compose.vibepod.yaml up --build -d
```

For a different existing network:

```sh
VIBEPOD_NETWORK=my-vibepod-network \
  docker compose -f compose.yaml -f compose.vibepod.yaml up --build -d
```

Use the same two `-f` options for subsequent `up`, `logs`, `ps` and `down` commands.
Compose will not create or remove the external network.

**One URL works everywhere:** `http://bookstack-mcp.localhost:8000/mcp`. In your browser the name
means your own machine, where the port is published; on the Docker network it is an alias of the
server. In the agent:

```sh
claude mcp add --transport http bookstack http://bookstack-mcp.localhost:8000/mcp
```

Then `/mcp`, Authenticate, and open the link in the host's browser. After you approve, the browser
goes to `http://localhost:<port>/callback?...`, which does not load because the client listens in
its container: paste that address into Claude Code, which asks for it. This is needed once per
connection. `http://bookstack-mcp:8000/mcp` works only with a grant token as a bearer token:
OAuth clients refuse to send tokens over plain HTTP to a name that is not local.

Some programs take names under `.localhost` for their own machine without asking Docker. For
those, a small forwarder ([`deploy/local/vibepod_forward.py`](deploy/local/vibepod_forward.py))
listens on the agent container's `127.0.0.1:8000` and relays to `bookstack-mcp:8000`. Claude Code
starts it by itself in this repository: [`.claude/settings.json`](.claude/settings.json) runs
[`deploy/local/vibepod-forward-hook.sh`](deploy/local/vibepod-forward-hook.sh) at session start,
which does nothing outside a container, where `bookstack-mcp` does not resolve, or where something
already listens on port 8000. If the server was not up yet, reconnect with `/mcp`. Elsewhere, run
it by hand from the repository's root inside the agent container (it needs `python3`):

```sh
python3 -I deploy/local/vibepod_forward.py 8000=bookstack-mcp:8000 &
```

The override adds `bookstack-mcp` to the allowed `Host` names, keeping those in
`BOOKSTACK_MCP_ALLOWED_HOSTS`. Host port bindings remain loopback-only. Other containers on the
network can reach the server and see its plain HTTP traffic, so use it only with containers you
trust and restricted BookStack credentials. VibePod's strict network mode keeps the agent off
`vibepod-network`, so it cannot reach the stack.

### Deploy with Docker

The [`Dockerfile`](Dockerfile) builds an image that serves the HTTP transport on port 8000 as uid 10001, runs on a read-only root filesystem with a tmpfs at `/tmp` and a volume at `/data` for the [accounts store](#accounts-grants-and-grant-tokens), and checks its own `/health`. [`deploy/compose.yml`](deploy/compose.yml) runs it behind [Caddy](https://caddyserver.com/), which serves the public URL over HTTPS with a certificate it gets by itself; the server publishes no port of its own. Keycloak is not part of it.

1. **BookStack.** Create the service account, its role and an API token as in [Prepare BookStack](#1-prepare-bookstack). Everyone who signs in acts as this one account (see the [security model](#security-model)).
2. **Secrets.** Write the token ID and secret to files in `deploy/secrets/` (it is git-ignored) that only the container's user, uid 10001, may read. In bash or zsh, from the repository's root:

   ```bash
   install -d -m 700 deploy/secrets
   (
     umask 077
     printf 'Token ID: '; read -rs id; echo; printf '%s\n' "$id" > deploy/secrets/bookstack_token_id
     printf 'Token secret: '; read -rs secret; echo; printf '%s\n' "$secret" > deploy/secrets/bookstack_token_secret
   )
   chmod 400 deploy/secrets/* && sudo chown 10001:10001 deploy/secrets/*
   ```

   Under rootless Docker, with `userns-remap` or in Docker Desktop, uid 10001 on the host is not uid 10001 in the container: in place of the last line, run `chmod 444 deploy/secrets/*`. The directory, mode 700, still keeps other users of the host out.

   To rotate the token, run `rm -f deploy/secrets/*`, the block again, then `docker compose -f deploy/compose.yml up -d --force-recreate bookstack-mcp`: the server reads the token only when it starts.

3. **Keycloak.** Set up the realm as in [Set up the Keycloak realm](#set-up-the-keycloak-realm), with the public URL as the audience.
4. **Configure.** In `deploy/compose.yml`, set `BOOKSTACK_URL`, `BOOKSTACK_MCP_PUBLIC_URL`, `BOOKSTACK_MCP_OAUTH_ISSUER` and any other [setting](#configuration). In `deploy/Caddyfile`, put the public URL's host name in place of `mcp.example.com`, and point that name at the Docker host, with ports 80 and 443 open. Its `request_body` limit, 15 MB, fits an upload of the default `BOOKSTACK_MCP_MAX_UPLOAD_BYTES`: raise both together.
5. **Start it** from the repository's root: build the image, test the BookStack settings with `check`, then start the server and Caddy.

   ```sh
   docker compose -f deploy/compose.yml build
   docker compose -f deploy/compose.yml run --rm bookstack-mcp check
   docker compose -f deploy/compose.yml up -d
   ```

   `docker compose -f deploy/compose.yml ps` shows the server `healthy` once BookStack answers, and `docker compose -f deploy/compose.yml logs bookstack-mcp` shows its log. MCP clients then use `https://mcp.example.com/mcp`. Behind nginx instead of Caddy, see the comment in `deploy/compose.yml`.

6. **First admin.** The compose file sets `BOOKSTACK_MCP_DB_PATH=/data/bookstack-mcp.sqlite3` on the `store` volume, so the web UI at `https://mcp.example.com/admin` is on. Create its first admin, with a password from the prompt: `docker compose -f deploy/compose.yml run --rm bookstack-mcp admin create --username alice`. Remove the setting, or keep the `/admin` path from the public, to run without accounts and grant tokens. Back the volume up (see [Accounts, grants and grant tokens](#accounts-grants-and-grant-tokens)).

### Security model

- OAuth decides who may use the server; BookStack sees one account. Every request acts as the BookStack user of `BOOKSTACK_TOKEN_ID`, whoever signed in, so give that user only what every user of the server may do, and use `BOOKSTACK_MCP_GRANT` or `BOOKSTACK_MCP_SCOPE` (with `d` or `delete` entries only where everyone who can sign in may delete), `BOOKSTACK_MCP_READ_ONLY` and, without a grant, `BOOKSTACK_MCP_ALLOW_DELETE`, which apply to every request as over stdio. BookStack's audit log shows that one user; the server's log line for each tool call and resource read names the token's `sub` (the Keycloak user, or `user:<id>` for an account of this server) and `azp` (the client, or `grant:<id>`, followed by `/connection:<id>` for a client that signed in), never the token, so actions can be traced to a person.
- A request cannot pick another BookStack: the BookStack URL and token come from the server's environment only, never from request headers.
- With the built-in sign-in, the server keeps only hashes of the tokens it issues and looks each one up at every request. A sign-in code works once, within a minute; a refresh token is replaced each time it is used, and an old one coming back later than 30 seconds after ends the connection, since someone else may hold a copy.
- With Keycloak, each token must be an access token (`typ` `Bearer`, not an ID or refresh token) signed by one of the realm's signing keys (RS256; keys published for encryption do not count), issued by `BOOKSTACK_MCP_OAUTH_ISSUER`, for the audience and with the required scopes, name its user (`sub`), and carry an expiry (`exp`) that has not passed and no `nbf` more than 30 seconds ahead; anything else gets a 401, and the log a warning naming the client and the reason. The realm's keys are fetched from Keycloak when a token first needs them and again for a key the server does not know, with the system's CA certificates (or those named by `SSL_CERT_FILE` or `SSL_CERT_DIR`; `BOOKSTACK_MCP_CA_BUNDLE` applies to BookStack only).
- The `Host` header must name the public URL's host, a host in `BOOKSTACK_MCP_ALLOWED_HOSTS`, a loopback address or the address the request came in on (with `BOOKSTACK_MCP_HOST=0.0.0.0`, any of the machine's addresses) (421 otherwise), and an `Origin` header the public URL, the request's own origin, or with a loopback `Host` any loopback origin (403 otherwise), against DNS rebinding and other web pages calling the server from a browser.
- `/health` and the OAuth metadata answer without a token and reveal nothing about BookStack beyond whether it answers.
- In the web UI (`/admin`, with `BOOKSTACK_MCP_DB_PATH`), an admin has no allowance: their grants are bounded by the server's own limits only. Making a user an admin therefore lets that user's existing grants give their full entries at once; making an admin a user again bounds their grants by the allowance row they had before, if any, or gives them nothing. Check a user's grants under "All grants" before changing their role.

## Accounts, grants and grant tokens

The HTTP server can keep accounts of its own. People with an account make grants and use them from MCP clients, either by [signing in from the client](#how-the-built-in-sign-in-works) or with a bearer token issued by hand, a grant token, which also works beside Keycloak. Each grant is a list of shelf, book, chapter and page entries as in [Limiting the server with a grant](#limiting-the-server-with-a-grant), that can only be narrower than what the server allows. The accounts, allowances, grants and the audit log live in one SQLite file, and people manage them in a small web UI at `{BOOKSTACK_MCP_PUBLIC_URL}/admin`. Everything stays off until `BOOKSTACK_MCP_DB_PATH` is set; over stdio it does nothing.

1. **Turn it on.** Set `BOOKSTACK_MCP_DB_PATH` to the absolute path of the store file, on a local filesystem (not a network share) in a directory that exists. The server creates the file, readable by its user only (mode 0600), and refuses one that others may read. `bookstack-mcp check` reports the file without creating, migrating or writing it, and leaves no side files; it reads the main file only, so while the server runs it may show data from before the last checkpoint.
2. **Create the first admin** on the host, with the same settings:

   ```sh
   bookstack-mcp admin create --username alice
   ```

   The password comes from a prompt (or the first line of stdin), never from an argument or the environment. `admin reset-password --username alice` sets a new one and `admin list` shows the users.
3. **Sign in** at `https://mcp.example.com/admin`. Admins create users there: the new user's one-time password is shown once, and the user must choose their own at the first sign-in. A user name gets 5 failed sign-ins, and a client address 20, within 15 minutes before further attempts fail; the limits are kept in memory, so a restart clears them. A sign-in lasts `BOOKSTACK_MCP_UI_SESSION_MINUTES` (480 by default) from the moment of sign-in, with no extension while it is used, and ends earlier when a user is disabled or signs out.
4. **Set allowances.** A user can grant only what their allowance, set by an admin under Users, allows (the same entries as a grant, narrower than the server's own `BOOKSTACK_MCP_GRANT`). A new user with no allowance can grant nothing. An admin has no allowance, so their grants are bounded only by the server's own limits: making a user an admin drops the allowance's effect, as the [security model](#security-model) says.
5. **Make a grant.** Under Grants a user makes a grant, adds items to it and sets their rights (`r`, `c`, `u`, `d`). Items are found by a search (a part of the name, filtered by type, sorted by two fields such as type and last update, 10 to 100 a page) or chosen in a picker that browses BookStack one level at a time, both without JavaScript; they show only what the user may grant. An item with an entry of its own gets that entry's rights only: with `shelf:3=rc,book:1=r` nothing can be created in book 1, although it is on shelf 3. Likewise, a carve-out (empty rights) hides an item inside one the grant allows. With the built-in sign-in that is all: clients ask for the grant when they sign in.
6. **Issue a token by hand** only for clients without OAuth, or beside Keycloak, with a lifetime of 7, 30, 90 or 365 days. The token, `bsmcp_gt_` followed by 43 characters, is shown once, in the answer to issuing it: copy it then, since the server keeps only its SHA-256. Rotating a token replaces it; revoking the grant ends it, and every client connected to it, at the next request. Use it in an MCP client as a bearer token:

   ```sh
   claude mcp add --transport http bookstack https://mcp.example.com/mcp \
     --header "Authorization: Bearer bsmcp_gt_..."
   ```

What a request under a grant may do is the intersection of three limits, worked out for every request: the grant's entries, the allowance of the user who issued it and the server's own `BOOKSTACK_MCP_GRANT`, `BOOKSTACK_MCP_SCOPE` and `BOOKSTACK_MCP_READ_ONLY`. A lowered allowance or an edited grant applies at the next request; a token whose grant is revoked, that is expired, or whose owner is disabled, gets a 401 at the next request. The tool list shows only the tools the request may use, and one that is hidden is refused like an unknown tool. Deletes need `d` in the grant and `BOOKSTACK_MCP_ALLOW_DELETE=true` or an entry with `d` in the server's own grant before any grant can delete. BookStack still sees only the service account: the grant decides what this server allows, not who BookStack thinks it is.

Back up the store like a secret: it holds password hashes and the hashes of tokens and sessions, and whoever can write it can create grants. A consistent copy while the server runs: `sqlite3 store.sqlite3 ".backup copy.sqlite3"`. The `/admin` pages use a session cookie of their own and never a bearer token, send no script and cannot be framed; see [docs/security.md](docs/security.md).

## Troubleshooting

Run `bookstack-mcp check` first: it shows BookStack's answer and a hint. Tool errors carry the same message to the assistant.

| Status | Meaning | Fix |
| --- | --- | --- |
| 401 | The token is wrong. | Check `BOOKSTACK_TOKEN_ID` and `BOOKSTACK_TOKEN_SECRET`, or create a new token on the user. |
| 403 "The authorization token used has expired" | The token is past its expiry date. | Give the token a later expiry date, or create a new token and update `BOOKSTACK_TOKEN_ID` and `BOOKSTACK_TOKEN_SECRET`. |
| 403 "does not have permission to make API calls" | The user's role lacks "Access system API". | Add "Access system API" to the assistant's role. |
| 403 on a write | The role may not create, update or delete there. | Grant create, update or delete permission on that shelf, book, chapter or page, or on the role. |
| 404 | The item does not exist, or the assistant's user may not see it. | Check the id, and the view permissions of the assistant's role on that item. |
| 429 | Rate limited by BookStack. | Lower `BOOKSTACK_MCP_REQUESTS_PER_MINUTE`, or raise `API_REQUESTS_PER_MIN` on the BookStack server. |

BookStack writes its messages in the language of its `APP_LANG`, and answers an expired token and a missing "Access system API" permission like any other refusal: a 403 with nothing else to tell them apart. The server recognises the two by BookStack's English messages, so on an instance in another language a tool call refused for either reason gets the hint for a missing permission. `bookstack-mcp check` and the startup warning name both causes in any language: they ask for BookStack's version, which needs nothing but API access.

Pages written as markdown that open in the WYSIWYG editor mean the role lacks "Change page editor".

An `upload_image` note that the stored URL does not end in the file name sent means BookStack cut the URL to fit its database (191 characters), so it does not lead to the file. The server shortens the file name to fit after BookStack's own URL, its `APP_URL` as BookStack reports it (`BOOKSTACK_URL` when BookStack could not be read at startup), but BookStack starts image URLs with its `STORAGE_URL` instead when that is set, or with the S3 bucket's URL for S3 storage, and a longer base leaves less room. Upload the image under a shorter name, or shorten `STORAGE_URL`.

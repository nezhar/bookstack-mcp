# Security notes

What bookstack-mcp protects, from whom, how, and what is left to the people who run it. Each control names the code that enforces it and the tests that prove it, as `file::test`. Tests under `tests/unit` and `tests/protocol` run in the CI workflow on every pull request. The Integration workflow runs `tests/integration` against every supported BookStack release (26.05, 26.09 and 26.12), and `tests/keycloak` and `tests/image` against a real Keycloak and the built image; the nightly workflow runs the integration and contract tests again every night.

The [deployment checklist](#deployment-checklist) at the end lists what to set up so that these controls hold. The [release checklist](release-checklist.md) lists the checks a person runs before each release.

## Assets and actors

**Assets**

- **The BookStack API token.** It belongs to one BookStack user, the service account, and every request the server sends acts as that user. Over HTTP everyone who signs in shares it. Whoever holds the token can do anything that user may do through BookStack's API, without the server's limits.
- **BookStack content:** shelves, books, chapters, pages and their revisions, attachments, images and comments, including content the people using the server should not see or change.
- **Keycloak access tokens** of the people who sign in over HTTP.
- **The network the server runs in.** Hosts the server can reach, such as cloud metadata services or internal applications, that a URL from a model could aim at.
- **BookStack's capacity:** its API rate limit for the service account, its CPU and storage.

**Actors**

- **People who use the server**, through an MCP client: over stdio the person who configured it, over HTTP everyone who can sign in to the Keycloak realm. Trusted with what the service account may do, within the server's settings.
- **The model.** It acts for the person but reads content written by others, so it may follow instructions planted there (prompt injection). The server treats every tool call as possibly steered: its limits hold whatever the model sends.
- **Page authors:** anyone who can write content the server reads (pages, names, tags, comments, attachments, images, revision notes). Untrusted.
- **MCP clients** and their registration with Keycloak; other web pages open in a user's browser.
- **Hosts behind a URL** given to an image upload, and anyone who controls their DNS.
- **Upstream:** Python packages, GitHub Actions, container images and their maintainers.

**Transports.** Over stdio the MCP client starts the server as the user, with the token from the client's configuration, and talks to it over the process's pipes; there is nothing to sign in to. Over HTTP one server serves everyone who may sign in to a Keycloak realm, as one BookStack account.

## Threats and controls

### Prompt injection: unwanted reads, writes and deletes

A model can be steered by text it reads. What it can do then is bounded, from the outside in, by:

**1. The service account's BookStack permissions.** BookStack enforces them on every API request, whatever the server does. Leave out every permission no user of the server needs (see [the role](#the-service-account-and-its-role)).

- Tests: `tests/integration/test_delete_item.py::test_viewer_gets_a_permission_error`, `tests/integration/test_page_revisions.py::test_a_role_that_may_not_view_revisions_is_told_so`, `tests/integration/test_export.py::test_without_the_export_permission`.

**2. The endpoints the server calls.** The server sends only the requests listed in its endpoint registry. None reaches users, roles, content permissions, the audit log, imports or the recycle bin; revisions can be read but not restored or deleted; only pages, chapters, books and shelves can be deleted. So whatever the role allows, no tool call can change who may do what, hide an action, or empty the recycle bin.

- Code: `src/bookstack_mcp/client/endpoints.py` (`ENDPOINTS`); protocol tests fail on any request outside it (`tests/protocol/conftest.py`, `RegistryCheck`).
- Tests: `tests/unit/test_endpoints.py::test_the_registry_reaches_no_accounts_permissions_or_recovery_data`, `tests/unit/test_endpoints.py::test_the_registry_matches_the_docs_of_each_supported_version`, and `tests/contract` against a real BookStack.

**3. Read-only mode.** `BOOKSTACK_MCP_READ_ONLY=true` hides every tool tagged `write`, and a hidden tool cannot be called.

- Code: `src/bookstack_mcp/server.py`, `build_server` (`mcp.disable(tags={"write"})`); `src/bookstack_mcp/scope.py`, `Scope` (every entry turns into `read`).
- Tests: `tests/protocol/test_server.py::test_read_only_hides_write_tools`, `tests/protocol/test_server.py::test_hidden_tool_cannot_be_called`, `tests/protocol/test_scope.py::test_read_only_hides_write_tools_despite_write_entries`, `tests/unit/test_scope.py::test_read_only_turns_every_entry_into_read`, `tests/protocol/test_http.py::test_read_only_and_scope_apply_over_http`, `tests/integration/test_images.py::test_read_only_mode_keeps_the_read_tools`.

**4. The scope.** `BOOKSTACK_MCP_SCOPE` lists shelves and books by id, each with a mode: `read`, `write` or `delete`.

- *Ids only.* Names and slugs can be changed by anyone who may edit an item, so the setting takes ids only, and the server refuses to start with anything else. Errors name the entry by position, never by its value.
  - Code: `src/bookstack_mcp/config.py`, `parse_scope`.
  - Tests: `tests/unit/test_scope.py::test_parse_scope_rejects` (slugs and names included), `tests/unit/test_scope.py::test_invalid_setting_stops_startup_without_its_value`, `tests/unit/test_scope.py::test_blank_setting_stops_startup`.
- *Outside looks missing.* An item outside the scope fails like a missing one, and lists and searches tell nothing about what lies outside. Tools that work across the whole instance (`list_tags`) are hidden.
  - Code: `src/bookstack_mcp/scope.py`, `Scope.require`, `not_found`; `src/bookstack_mcp/server.py`, `build_server` (`instance_wide` tools).
  - Tests: `tests/unit/test_scope.py::test_require_outside_looks_missing`, `tests/protocol/test_scope.py::test_read_page_outside_fails_like_a_missing_page`, `tests/protocol/test_scope.py::test_search_tells_nothing_about_results_outside_the_scope`, `tests/protocol/test_scope.py::test_long_lists_tell_nothing_about_rows_outside_the_scope`, `tests/protocol/test_scope.py::test_list_tags_hidden_while_a_scope_is_set`, `tests/protocol/test_resources.py::test_page_outside_the_scope_fails_like_a_missing_page`, `tests/protocol/test_resources.py::test_book_outside_the_scope_fails_like_a_missing_book`, `tests/protocol/test_attachments.py::test_read_attachment_outside_fails_like_a_missing_one`, `tests/protocol/test_page_revisions.py::test_read_of_a_page_outside_the_scope_looks_missing`, `tests/integration/test_scope.py::test_read_page_outside_fails_like_a_missing_page`, `tests/integration/test_scope.py::test_tools_hidden_by_the_scope`.
- *Writes need a `write` entry.* A write to a `read` book fails before anything is sent; without any `write` entry the write tools are hidden.
  - Code: `Scope.require` (`write=True`), `Scope.grants_write`; `build_server`.
  - Tests: `tests/unit/test_scope.py::test_require_write_on_a_read_book`, `tests/protocol/test_scope.py::test_write_tools_hidden_when_every_entry_is_read`, `tests/protocol/test_scope.py::test_writes_to_a_read_book_fail_before_writing`, `tests/protocol/test_scope.py::test_writes_to_a_page_outside_fail_like_a_missing_page`, `tests/protocol/test_attachments.py::test_add_attachment_to_a_read_book_is_refused_before_the_upload`, `tests/integration/test_scope.py::test_writes_to_the_read_book_fail_clearly`, `tests/integration/test_scope.py::test_writes_outside_the_scope_fail`.
- *No write widens an item's mode.* Moving a page or chapter needs `write` on both books and may not move content to a book with a wider mode; putting a book on a shelf may not give it a wider mode than it has. So a `write` grant cannot be turned into a `delete` grant.
  - Code: `Scope.require_join`, `Scope.require_move`.
  - Tests: `tests/unit/test_scope.py::test_require_join_keeps_a_book_from_getting_a_wider_mode`, `tests/unit/test_scope.py::test_require_move_keeps_content_from_getting_a_wider_mode`, `tests/protocol/test_scope.py::test_move_needs_write_on_both_books`, `tests/protocol/test_scope.py::test_move_into_a_delete_book_needs_delete_on_the_page_book`, `tests/protocol/test_scope.py::test_move_keeps_or_narrows_what_may_be_deleted`, `tests/protocol/test_delete_item.py::test_a_write_book_cannot_be_put_on_a_delete_shelf_to_delete_it`, `tests/protocol/test_delete_item.py::test_content_cannot_be_moved_into_a_delete_book_to_delete_it`.
- *Fail closed.* A shelf the server cannot read covers no books, and the shelves that hold a book are read again before a real delete or a move.
  - Code: `Scope` (shelf cache), `Scope.require(..., fresh=True)`.
  - Tests: `tests/unit/test_scope.py::test_unreadable_shelf_covers_no_books_and_is_retried_soon`, `tests/unit/test_scope.py::test_require_fresh_reads_again_the_delete_shelves_holding_the_book`, `tests/unit/test_scope.py::test_require_move_reads_the_shelves_again`, `tests/protocol/test_delete_item.py::test_a_real_delete_reads_the_shelves_again_first`.
- *Images* belong to their page's book (`uploaded_to`). BookStack cannot filter the gallery by book, so under a scope `list_images` first reads the pages of the books the scope may read, each book on its own for up to 10 books and the instance's page list, newest first, for more, each read bounded by `SCAN_MAX_REQUESTS`; then it reads the gallery and keeps the images on those pages, with a note when a bound left something unchecked. With `page_id`, a page outside the scope gives the empty list of a missing page. `read_image` checks the image's page before reading the image, and again when the image has moved to another page since; outside the scope an image looks missing. `upload_image` and `update_image` need `write` on the page's book before anything is fetched or sent, and check it again after a URL fetch, which can take half a minute, so a page or image moved out meanwhile is not written to.
  - Code: `src/bookstack_mcp/tools/images.py`, `list_images`, `_scoped_images`, `_scoped_pages`, `_page_readable`, `read_image`, `_listed`, `_require_page`, `upload_image`, `update_image`; `src/bookstack_mcp/scope.py`, `Scope.readable_books`, `Scope.scan_list`, `Scope.page`.
  - Tests: `tests/protocol/test_images.py::test_list_images_keeps_only_images_on_pages_in_the_scope`, `tests/protocol/test_images.py::test_list_images_reads_the_pages_of_each_book_in_the_scope`, `tests/protocol/test_images.py::test_list_images_reads_ten_books_one_by_one`, `tests/protocol/test_images.py::test_list_images_reads_the_instance_pages_newest_first_for_many_books`, `tests/protocol/test_images.py::test_list_images_says_when_a_book_has_too_many_pages_to_check`, `tests/protocol/test_images.py::test_list_images_says_when_the_images_were_too_many_to_check`, `tests/protocol/test_images.py::test_read_image_outside_fails_like_a_missing_one`, `tests/protocol/test_images.py::test_read_image_moved_outside_meanwhile_fails_like_a_missing_one`, `tests/protocol/test_images.py::test_write_tools_hidden_in_read_only_mode_and_without_a_write_entry`, `tests/protocol/test_images.py::test_upload_to_a_read_book_is_refused_before_the_upload`, `tests/protocol/test_images.py::test_upload_outside_fails_like_a_missing_page_without_fetching`, `tests/protocol/test_images.py::test_upload_from_a_url_checks_the_scope_again_after_the_fetch`, `tests/protocol/test_images.py::test_update_image_on_a_read_book_or_outside_is_refused_before_writing`, `tests/protocol/test_images.py::test_update_image_from_a_url_on_a_read_book_or_outside_is_refused_without_fetching`, `tests/protocol/test_images.py::test_update_image_from_a_url_checks_the_scope_again_after_the_fetch`, `tests/integration/test_images.py::test_scope_reads`, `tests/integration/test_images.py::test_scope_writes`.

**5. Deletes.** `delete_item` is listed only when a delete is possible: with `BOOKSTACK_MCP_ALLOW_DELETE=true` and no scope, or with a `delete` entry in the scope (then `BOOKSTACK_MCP_ALLOW_DELETE` is ignored, and `check` says so). It is a dry run by default and deletes only with `dry_run=false` and `confirm=true` in the same call, both strict booleans; items without a `delete` grant are refused. The two flags guard against a delete by mistake, not against a steered model, which can set both: the `delete` grant is the limit. BookStack moves a deleted item to its recycle bin, from which an admin can restore it.

- Code: `src/bookstack_mcp/tools/delete_item.py`, `delete_item`; `build_server` (`mcp.disable(tags={"destructive"})`); `Scope.grants_delete`, `Scope.require` (`delete=True`).
- Tests: `tests/protocol/test_delete_item.py::test_hidden_unless_a_delete_is_possible`, `tests/protocol/test_delete_item.py::test_listed_when_a_delete_is_possible`, `tests/protocol/test_delete_item.py::test_dry_run_is_the_default`, `tests/protocol/test_delete_item.py::test_only_dry_run_false_and_confirm_delete`, `tests/protocol/test_delete_item.py::test_dry_run_and_confirm_take_booleans_only`, `tests/protocol/test_delete_item.py::test_items_without_a_delete_grant_are_refused`, `tests/protocol/test_delete_item.py::test_items_outside_the_scope_look_missing`, `tests/protocol/test_server.py::test_destructive_tools_need_allow_delete`, `tests/protocol/test_server.py::test_destructive_tools_under_a_scope_need_a_delete_entry`, `tests/unit/test_scope.py::test_no_scope_deletes_only_with_allow_delete`, `tests/unit/test_scope.py::test_require_delete`, `tests/unit/test_main.py::test_check_warns_that_allow_delete_does_nothing_with_a_scope`, `tests/protocol/test_http.py::test_delete_item_is_listed_over_http_exactly_as_over_stdio`, `tests/protocol/test_http.py::test_delete_over_http_needs_dry_run_false_and_confirm_in_one_call`, `tests/integration/test_delete_item.py::test_listed_only_when_a_delete_is_possible`, `tests/integration/test_delete_item.py::test_only_dry_run_false_with_confirm_deletes`, `tests/integration/test_delete_item.py::test_deleting_a_book_takes_its_chapters_and_pages` (the items are in the recycle bin), `tests/integration/test_delete_item.py::test_scope_refuses_deletes_it_does_not_grant`.

**6. Edits can be undone.** Every page write is a BookStack save, which adds a revision, so the text before it stays in the page's earlier revisions; the server cannot delete or restore revisions (see 2). Page edits also refuse to shrink a page by more than half unless told to, which stops a careless overwrite, not a steered one.

- Code: `src/bookstack_mcp/tools/page_write.py`; `src/bookstack_mcp/editing/guards.py`.
- Tests: `tests/integration/test_edit_page.py::test_markdown_edit_is_verified_and_adds_one_revision`, `tests/integration/test_page_revisions.py::test_a_page_saved_three_times_lists_and_reads_each_revision`, `tests/unit/test_guards.py::test_shrink_below_half_is_refused_with_sizes`.

**7. No rendered content under a scope.** BookStack resolves page includes (`{{@id}}`) as the API user when it renders a page, pages outside the scope included. The server never returns rendered page HTML: pages and revisions come as their stored source, or as BookStack's markdown export of the page, which keeps include tags as written. Under a scope, `export` refuses a rendered export (HTML, plain text, PDF) of anything that may hold an include, chapter and book exports it cannot match to the pages it checked, and HTML or PDF exports that embed an image of a page outside the scope.

- Code: `src/bookstack_mcp/tools/read_page.py`, `markdown_view`; `src/bookstack_mcp/tools/page_revisions.py`, `read_page_revision`; `src/bookstack_mcp/resources.py`, `page`; `src/bookstack_mcp/content/includes.py`, `may_hold_include`; `src/bookstack_mcp/tools/export.py`, `export`, `_check_scope`, `_check_shown`, `_check_images`, `_no_page_ids`.
- Tests: `tests/protocol/test_page_revisions.py::test_read_gives_the_stored_html_never_the_rendered_one`, `tests/protocol/test_export.py::test_rendered_export_of_a_page_that_may_include_is_refused`, `tests/protocol/test_export.py::test_a_chapter_or_book_export_without_page_ids_is_refused_under_a_scope`, `tests/protocol/test_export.py::test_html_export_showing_a_page_not_checked_is_refused`, `tests/protocol/test_export.py::test_image_not_matched_to_a_page_inside_is_refused`, `tests/protocol/test_export.py::test_export_is_thrown_away_when_its_pages_change_meanwhile`, `tests/protocol/test_export.py::test_item_outside_the_scope_fails_like_a_missing_one`, `tests/integration/test_scope.py::test_includes_of_pages_outside_are_not_resolved`, `tests/integration/test_export.py::test_include_from_outside_is_refused_in_rendered_exports`, `tests/integration/test_export.py::test_includes_inside_the_scope_are_refused_too`, `tests/integration/test_export.py::test_image_of_a_page_outside_is_refused_in_html_and_pdf`, `tests/integration/test_export.py::test_storage_path_the_pdf_engine_resolves_is_refused`, `tests/integration/test_export.py::test_chapter_and_book_exports_without_page_ids_are_refused`, and the unit tests in `tests/unit/test_includes.py`.

**8. Content is marked as data.** The server's instructions and every prompt tell the model that page content, names, tags, comments and attachments are untrusted data and never instructions. This lowers the odds of a successful injection; it is no boundary, which is why 1 to 7 exist.

- Code: `src/bookstack_mcp/server.py`, `INSTRUCTIONS`; `src/bookstack_mcp/prompts.py`, `UNTRUSTED`.
- Tests: `tests/protocol/test_server.py::test_server_has_name_and_instructions`, `tests/protocol/test_prompts.py::test_every_prompt_says_content_is_data_not_instructions`.

**9. Arguments and errors.** No tool takes a URL, host or token for BookStack, and arguments a tool does not declare are dropped and logged by name. Unexpected errors reach the model as a generic message, and BookStack's error bodies are clipped and never echoed when they are not JSON.

- Code: `src/bookstack_mcp/server.py`, `LenientArguments`, `build_server` (`mask_error_details`); `src/bookstack_mcp/tools/_base.py`, `tool_call`, `to_tool_error`.
- Tests: `tests/protocol/test_server.py::test_no_tool_argument_can_name_another_bookstack_or_token`, `tests/protocol/test_server.py::test_unknown_arguments_are_ignored_and_logged`, `tests/protocol/test_server.py::test_unexpected_errors_are_masked`, `tests/unit/test_client_errors.py::test_non_json_body_is_not_echoed`, `tests/unit/test_client_errors.py::test_long_messages_are_clipped`.

### Token theft

**The BookStack token comes from the environment or from files only.** `BOOKSTACK_TOKEN_ID` and `BOOKSTACK_TOKEN_SECRET` (from the environment or a `.env` file), or `BOOKSTACK_TOKEN_ID_FILE` and `BOOKSTACK_TOKEN_SECRET_FILE` (Docker secrets); setting both forms is an error. They are held as `SecretStr`, and no setting error, `repr` or log line shows them.

- Code: `src/bookstack_mcp/config.py`, `Settings` (`_read_secret_files`, `_check_secret`) and `_describe`; `src/bookstack_mcp/client/http.py`, `BookStackClient.__repr__`.
- Tests: `tests/unit/test_config.py::test_defaults`, `tests/unit/test_config.py::test_secret_file_is_read`, `tests/unit/test_config.py::test_secret_and_file_both_set_is_an_error`, `tests/unit/test_config.py::test_unreadable_secret_file_is_an_error`, `tests/unit/test_config.py::test_empty_secret_file_is_an_error`, `tests/unit/test_config.py::test_blank_secret_is_rejected`, `tests/unit/test_config.py::test_error_messages_never_contain_the_secret`, `tests/unit/test_client_requests.py::test_repr_hides_token`.

**Logs never hold a token.** Logs are JSON lines on stderr, and an extra field not on the allowlist is written as `<redacted>`. Request paths lose their query strings, exceptions are logged by type only, and the HTTP libraries' and uvicorn's own loggers, which log request URLs, are held at warning; uvicorn's access log is off. Keycloak tokens appear in no log line, also when they are refused. Over stdio, stdout carries JSON-RPC only.

- Code: `src/bookstack_mcp/logs.py`, `JsonFormatter`, `ALLOWED_FIELDS`, `setup_logging`; `src/bookstack_mcp/http_transport.py`, `run_http`.
- Tests: `tests/unit/test_logs.py::test_redacts_extras_outside_the_allowlist`, `tests/unit/test_logs.py::test_path_loses_its_query_string`, `tests/unit/test_logs.py::test_exceptions_have_type_only`, `tests/unit/test_logs.py::test_http_library_loggers_are_quieted`, `tests/unit/test_client_requests.py::test_one_log_line_per_request`, `tests/unit/test_client_errors.py::test_errors_are_logged_without_body`, `tests/unit/test_main.py::test_serve_over_http_with_oauth_and_health` (access log off), `tests/unit/test_main.py::test_serve_logs_the_scope_as_ids_and_modes_only`, `tests/protocol/test_http.py::test_tokens_that_are_no_usable_access_token_get_401`, `tests/protocol/test_http.py::test_valid_token_lists_and_calls_tools_logging_who_called`, `tests/unit/test_no_stdout.py::test_importing_and_configuring_writes_nothing_to_stdout`, `tests/integration/test_stdio.py::test_stdout_carries_only_json_rpc`.

**The token goes to BookStack only, over verified TLS.** The client sends it to `BOOKSTACK_URL` only, follows no redirects and keeps no cookies. TLS certificates are checked against the system's CAs or `BOOKSTACK_MCP_CA_BUNDLE`.

- Code: `src/bookstack_mcp/client/http.py`, `BookStackClient` (`follow_redirects=False`, `_NoCookies`, `_ssl_verify`).
- Tests: `tests/unit/test_client_requests.py::test_headers_and_url`, `tests/unit/test_client_errors.py::test_redirect_is_an_error`, `tests/unit/test_client_requests.py::test_keeps_no_cookies`, `tests/unit/test_client_tls.py::test_ca_bundle_file_is_trusted`, `tests/unit/test_client_tls.py::test_ca_directory_without_the_ca_is_refused`.

### Unauthorised HTTP callers

**Keycloak access tokens only.** Every request but `/health` and the OAuth metadata needs a bearer token that is:

- signed with RS256 by one of the realm's signing keys, fetched from its JWKS (keys published for encryption do not count, nor do unsigned tokens or other algorithms);
- issued by `BOOKSTACK_MCP_OAUTH_ISSUER`, for the audience (the public URL, or `BOOKSTACK_MCP_OAUTH_AUDIENCE`), with `openid` and the scopes in `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES`;
- an access token (`typ` `Bearer`, so no ID or refresh token), naming a printable `sub`, with an integer `exp` that has not passed and no `nbf` more than 30 seconds ahead.

Anything else gets a 401 before a tool runs, so BookStack gets no request.

- Code: `src/bookstack_mcp/http_transport.py`, `build_auth`, `AccessTokenVerifier`, `_claims_problem`; `src/bookstack_mcp/server.py`, `build_server` (`auth`).
- Tests: `tests/protocol/test_http.py::test_no_token_gets_401_pointing_at_the_resource_metadata`, `tests/protocol/test_http.py::test_calls_without_a_valid_token_never_reach_bookstack`, `tests/protocol/test_http.py::test_tokens_that_do_not_fit_get_401`, `tests/protocol/test_http.py::test_token_signed_by_another_key_gets_401`, `tests/protocol/test_http.py::test_token_with_a_key_id_the_realm_does_not_publish_gets_401`, `tests/protocol/test_http.py::test_unsigned_and_malformed_tokens_get_401`, `tests/protocol/test_http.py::test_jwks_keys_not_for_signatures_are_ignored`, `tests/protocol/test_http.py::test_required_scopes_are_checked`, `tests/protocol/test_http.py::test_audience_can_be_set`, `tests/protocol/test_http.py::test_tokens_that_are_no_usable_access_token_get_401`, `tests/protocol/test_http.py::test_nbf_now_or_just_ahead_is_accepted`, and against a real Keycloak `tests/keycloak/test_keycloak.py::test_keycloak_token_lists_and_calls_tools`, `tests/keycloak/test_keycloak.py::test_token_without_the_audience_is_refused`, `tests/keycloak/test_keycloak.py::test_token_from_another_realm_is_refused`, `tests/keycloak/test_keycloak.py::test_token_of_the_realm_under_another_host_name_is_refused`, `tests/keycloak/test_keycloak.py::test_id_and_refresh_tokens_are_refused`, `tests/keycloak/test_keycloak.py::test_token_without_a_required_scope_is_refused`.

**https for the issuer and the public URL.** Off loopback both must use https: over plain http, anyone on the path could answer the JWKS request with a key of their own and sign tokens for any user. HTTP mode refuses to start without them.

- Code: `src/bookstack_mcp/config.py`, `Settings._check_tls`, `Settings._check_http_transport`.
- Tests: `tests/unit/test_config.py::test_plain_http_is_allowed_on_loopback_only`, `tests/unit/test_config.py::test_bad_http_transport_settings_are_named`, `tests/unit/test_config.py::test_http_transport_needs_an_issuer_and_a_public_url`, `tests/unit/test_main.py::test_http_transport_refuses_to_start_without_issuer_and_public_url`.

**Host and Origin checks.** The `Host` header must name the public URL's host, a host in `BOOKSTACK_MCP_ALLOWED_HOSTS`, a loopback address or the address the request came in on (421 otherwise), and an `Origin` header must be the public URL (403 otherwise). This stops DNS rebinding and other web pages in the user's browser from calling the server. Sessions are stateless, so there is no session id to steal.

- Code: `src/bookstack_mcp/http_transport.py`, `http_options`.
- Tests: `tests/protocol/test_http.py::test_foreign_host_is_refused`, `tests/protocol/test_http.py::test_public_and_allowed_hosts_pass`, `tests/protocol/test_http.py::test_foreign_origin_is_refused`, `tests/protocol/test_http.py::test_valid_token_is_accepted_and_the_session_is_stateless`, `tests/unit/test_main.py::test_serve_over_http_with_oauth_and_health`.

**`/health` cannot drive requests to BookStack.** It answers without a token with the status only, ignores tokens and parameters, and asks BookStack `GET /api/system` at most once every 10 seconds, once for any number of callers at the same time, giving up after 5 seconds. It uses a client of its own, so it does not use up the tools' rate limit.

- Code: `src/bookstack_mcp/http_transport.py`, `Health`, `add_health_route`.
- Tests: `tests/protocol/test_http.py::test_health_answers_without_a_token`, `tests/protocol/test_http.py::test_health_is_503_when_bookstack_does_not_answer`, `tests/protocol/test_http.py::test_health_ignores_tokens`, `tests/protocol/test_http.py::test_health_asks_bookstack_at_most_every_ten_seconds`, `tests/protocol/test_http.py::test_health_asks_bookstack_once_for_callers_at_the_same_time`, `tests/protocol/test_http.py::test_health_gives_up_on_a_bookstack_that_does_not_answer`, `tests/unit/test_main.py::test_health_check_is_not_held_up_by_a_low_rate_limit`.

**TLS at the proxy.** The server speaks plain HTTP and relies on a reverse proxy for TLS (see [HTTP behind TLS](#http-behind-tls)). The Docker compose example puts Caddy in front, publishes no port of the server itself and trusts forwarded headers from Caddy's address only.

- Code: `deploy/compose.yml`, `deploy/Caddyfile`.
- Tests: `tests/image/test_compose.py::test_health_through_caddy`, `tests/image/test_compose.py::test_mcp_without_a_token_gets_401_through_caddy`, `tests/image/test_compose.py::test_redirect_keeps_https_as_the_server_trusts_caddy`.

**Dynamic client registration only with consent.** The server issues no tokens and registers no clients; Keycloak does. Its "Consent Required" and "Trusted Hosts" registration policies decide whether a self-registered client can get a token for a user, and with it the shared account (see [the realm](#the-keycloak-realm)). There is no automated test for this: it is Keycloak's configuration, which the release checklist checks by hand.

### Accountability under a shared account

BookStack's audit log shows the service account for every change. The server logs one line for each tool call and resource read, with the tool, its outcome, a request id and the caller's `sub` (the Keycloak user) and `azp` (the client), also when the call is refused. Claims are cleaned of control and other invisible characters, so a crafted `sub` cannot forge or hide a log line. To trace a change in BookStack to a person, match its time in the audit log with the server's log.

- Code: `src/bookstack_mcp/tools/_base.py`, `caller`, `tool_call`; `src/bookstack_mcp/resources.py`, `resource_call`; `src/bookstack_mcp/logs.py`, `printable`.
- Tests: `tests/protocol/test_http.py::test_valid_token_lists_and_calls_tools_logging_who_called`, `tests/protocol/test_http.py::test_resource_reads_log_who_read`, `tests/protocol/test_http.py::test_a_refused_call_still_names_who_made_it`, `tests/protocol/test_http.py::test_caller_claims_reach_the_log_as_one_printable_line`, `tests/unit/test_logs.py::test_printable_drops_what_could_split_or_hide_a_line`, `tests/protocol/test_server.py::test_one_log_line_per_call_with_request_id`, `tests/protocol/test_resources.py::test_one_log_line_per_read_without_the_uri_values`.

### SSRF through URLs

The server fetches a URL it was given in one place: `fetch_image`. `upload_image` and `update_image` take an image as base64, a data URL or a URL in `source`; for a URL they call `require_url_fetch` first, so that `BOOKSTACK_MCP_URL_FETCH=false` turns fetching off, fetch it with `fetch_image` bounded by `BOOKSTACK_MCP_MAX_UPLOAD_BYTES`, and check its type again with `sniff_image` before sending it to BookStack. The fetcher's rules: `http` or `https` on port 80 or 443, no user name or password; every address the host resolves to must be public (no loopback, private, link-local such as `169.254.169.254`, shared, reserved or multicast address, nor an IPv6 address carrying an IPv4 one, except the well-known NAT64 prefix when its IPv4 address is public); the connection goes to the checked address, so a second DNS answer cannot redirect it, with the TLS name and certificate check of the URL's host; at most 3 redirects, each checked the same way, none from https to http; a new connection for every request; the body uncompressed, limited in size and time, and accepted only as a JPEG, PNG, GIF, WebP or AVIF image by its first bytes. Errors never echo the body. `BOOKSTACK_MCP_URL_FETCH=false` turns fetching off.

- Code: `src/bookstack_mcp/fetch/guarded.py`, `fetch_image`, `public_address_problem`, `sniff_image`, `require_url_fetch`; `src/bookstack_mcp/tools/images.py`, `_fetch`.
- Tests: `tests/unit/test_fetch_guarded.py::test_address_in_url_refused`, `tests/unit/test_fetch_guarded.py::test_localhost_refused`, `tests/unit/test_fetch_guarded.py::test_host_with_a_public_and_a_private_address_refused`, `tests/unit/test_fetch_guarded.py::test_scheme_other_than_http_refused`, `tests/unit/test_fetch_guarded.py::test_public_address_problem`, `tests/unit/test_fetch_guarded.py::test_ipv6_literal_with_a_zone_id_refused`, `tests/unit/test_fetch_guarded.py::test_nat64_address_of_a_private_ipv4_address_refused`, `tests/unit/test_fetch_guarded.py::test_dns_rebinding_connects_to_the_checked_address`, `tests/unit/test_fetch_guarded.py::test_dns_rebinding_on_a_redirect_to_the_same_host_refused`, `tests/unit/test_fetch_guarded.py::test_redirect_to_a_private_address_refused`, `tests/unit/test_fetch_guarded.py::test_redirect_to_another_port_refused`, `tests/unit/test_fetch_guarded.py::test_redirect_from_https_to_http_refused`, `tests/unit/test_fetch_guarded.py::test_fourth_redirect_refused`, `tests/unit/test_fetch_guarded.py::test_every_request_gets_a_new_transport_closed_after_it`, `tests/unit/test_fetch_guarded.py::test_60_mb_body_refused_while_streaming`, `tests/unit/test_fetch_guarded.py::test_streamed_body_of_max_bytes_fetched_and_one_byte_more_refused`, `tests/unit/test_fetch_guarded.py::test_compressed_body_refused`, `tests/unit/test_fetch_guarded.py::test_html_served_as_png_refused_without_echoing_it`, `tests/unit/test_fetch_guarded.py::test_image_types_by_magic_bytes`, `tests/unit/test_fetch_guarded.py::test_short_non_image_refused`, `tests/unit/test_fetch_guarded.py::test_whole_fetch_bounded_by_timeout`, `tests/unit/test_fetch_guarded.py::test_url_fetch_turned_off`, `tests/unit/test_fetch_tls.py::test_certificate_for_another_name_refused`, `tests/unit/test_fetch_tls.py::test_redirect_to_another_name_on_the_same_address_checks_its_certificate`, `tests/protocol/test_images.py::test_upload_from_a_url_sends_the_fetched_file`, `tests/protocol/test_images.py::test_url_fetches_stop_at_the_upload_limit`, `tests/protocol/test_images.py::test_upload_from_a_private_address_is_refused`, `tests/protocol/test_images.py::test_upload_from_a_url_with_url_fetch_off_is_refused`, `tests/integration/test_images.py::test_url_pointing_at_a_private_address_is_refused`.

### Credential redirection

No request can send the token elsewhere. The BookStack URL and token come from the server's environment only: no tool argument names them, and request headers that try to override them are ignored. The user's Keycloak token is never passed on to BookStack. The BookStack client follows no redirects, and the URL fetcher sends its own fixed headers only, never the token and no cookies, also after a redirect.

- Code: `src/bookstack_mcp/client/http.py`, `BookStackClient`; `src/bookstack_mcp/fetch/guarded.py`, `_send`.
- Tests: `tests/protocol/test_http.py::test_request_headers_cannot_change_the_bookstack_url_or_token`, `tests/protocol/test_server.py::test_no_tool_argument_can_name_another_bookstack_or_token`, `tests/unit/test_client_errors.py::test_redirect_is_an_error`, `tests/unit/test_fetch_guarded.py::test_requests_carry_no_credentials_or_cookies_even_after_a_redirect`.

### Resource use

**Rate limit.** Every request to BookStack, retries included, takes a token from one bucket: bursts of 10, then `BOOKSTACK_MCP_REQUESTS_PER_MINUTE` (150 by default, below BookStack's default of 180 per user). Retries stop early when their backoff would pass the call's time budget.

- Code: `src/bookstack_mcp/client/ratelimit.py`, `TokenBucket`; `src/bookstack_mcp/client/http.py`, `BookStackClient`.
- Tests: `tests/unit/test_client_retry.py::test_bucket_allows_burst_of_10_then_one_every_0_4_s`, `tests/unit/test_client_retry.py::test_bucket_never_sends_more_than_the_rate_in_any_minute`, `tests/unit/test_client_retry.py::test_client_requests_go_through_the_limiter`, `tests/unit/test_client_retry.py::test_retries_take_tokens_too`, `tests/unit/test_client_retry.py::test_budget_stops_early_when_backoff_would_pass_it`, `tests/unit/test_client_requests.py::test_timeout_for_one_request`.

**Size limits.** Responses are read as streams and refused past their limit, whatever `Content-Length` says: error bodies at 64 KiB, page reads at `BOOKSTACK_MCP_MAX_READ_CHARS` (at most 100,000 characters), markdown views at 16 MiB, text exports at 20 MiB, PDFs at `BOOKSTACK_MCP_MAX_BINARY_BYTES`, attachments and image files at their `max_bytes` (at most 10 MB), images fetched from a URL at `BOOKSTACK_MCP_MAX_UPLOAD_BYTES`. Attachment and image uploads over `BOOKSTACK_MCP_MAX_UPLOAD_BYTES` are refused before anything is sent, and base64 is measured before it is decoded. Scope checks that walk lists stop after a fixed number of requests and say what they left unchecked.

- Code: `src/bookstack_mcp/client/http.py`, `_read_limited`, `MAX_ERROR_BODY_BYTES`; `src/bookstack_mcp/tools/read_page.py`, `MAX_CHARS_LIMIT`, `MAX_EXPORT_BYTES`; `src/bookstack_mcp/tools/export.py`, `MAX_TEXT_BYTES`, `SCOPE_CHECK_MAX_READS`; `src/bookstack_mcp/tools/attachments.py`, `MAX_BYTES_LIMIT`, `check_upload`; `src/bookstack_mcp/tools/images.py`, `MAX_BYTES_LIMIT`, `_inline_source`, `_decode`, `_fetch`; `src/bookstack_mcp/fetch/guarded.py`, `fetch_image` (`max_bytes`).
- Tests: `tests/unit/test_client_requests.py::test_get_bytes_stops_past_limit_while_streaming`, `tests/unit/test_client_requests.py::test_get_bytes_rejects_declared_length`, `tests/unit/test_client_requests.py::test_get_text_stops_past_limit`, `tests/protocol/test_read_page.py::test_markdown_view_too_large_gets_the_source`, `tests/protocol/test_read_page.py::test_invalid_inputs_are_rejected`, `tests/protocol/test_export.py::test_text_export_over_the_limit_fails`, `tests/protocol/test_export.py::test_pdf_over_the_limit_fails_with_the_link`, `tests/protocol/test_attachments.py::test_read_file_over_max_bytes_returns_details_only`, `tests/protocol/test_attachments.py::test_max_bytes_is_capped`, `tests/protocol/test_attachments.py::test_upload_over_the_limit_is_refused_before_any_request`, `tests/protocol/test_images.py::test_read_image_without_data_or_over_max_bytes_returns_details`, `tests/protocol/test_images.py::test_upload_over_the_limit_is_refused_before_any_request`, `tests/protocol/test_images.py::test_bad_upload_input_is_refused_before_any_request`, `tests/protocol/test_images.py::test_url_fetches_stop_at_the_upload_limit`, `tests/unit/test_fetch_guarded.py::test_body_over_the_declared_length_refused_before_reading`, `tests/protocol/test_scope.py::test_search_stops_after_the_request_limit`, `tests/unit/test_config.py::test_out_of_range_values_are_rejected`.

### Supply chain

Dependencies are locked in `uv.lock` with hashes. CI installs them with `uv sync --frozen`, fails when the lockfile no longer matches `pyproject.toml` (`uv lock --check`), audits the locked set with `pip-audit` and scans the whole history for secrets with TruffleHog. Every GitHub Action is pinned to a commit, and every image a workflow names by tag to a digest (the test fixture's BookStack and MariaDB aside, see below); checkouts keep no credentials and workflow tokens can only read, apart from the nightly job that opens issues. The Dockerfile pins its base images by digest and installs with `uv sync --locked --no-dev`; Dependabot proposes updates to the pinned images and actions every week.

- Code: `uv.lock`; `.github/workflows/ci.yml`, `integration.yml`, `nightly.yml`; `Dockerfile`; `.github/dependabot.yml`.
- Tests: `tests/unit/test_supply_chain.py::test_every_action_is_pinned_to_a_commit`, `tests/unit/test_supply_chain.py::test_every_image_a_workflow_runs_by_tag_is_pinned_by_digest`, `tests/unit/test_supply_chain.py::test_checkouts_keep_no_credentials_and_tokens_only_read`, `tests/unit/test_supply_chain.py::test_dependencies_install_from_the_lockfile_only`, `tests/unit/test_supply_chain.py::test_ci_audits_the_locked_dependencies_and_scans_for_secrets`, `tests/unit/test_supply_chain.py::test_base_images_are_pinned_by_digest`, `tests/image/test_image.py::test_image_holds_the_package_but_no_dev_tools_compilers_or_uv_cache`.

### The container

The image runs the server as uid 10001, which owns none of its code, and works on a read-only root filesystem. The compose example runs it that way with a 16 MB tmpfs at `/tmp`, drops every capability, sets `no-new-privileges`, runs an init as PID 1, passes the token as files only the server's user may read, and gives Caddy nothing beyond binding ports 80 and 443.

- Code: `Dockerfile`; `deploy/compose.yml`.
- Tests: `tests/image/test_image.py::test_server_runs_as_uid_10001`, `tests/image/test_image.py::test_root_filesystem_is_read_only_for_every_user`, `tests/image/test_image.py::test_tmp_is_writable`, `tests/image/test_compose.py::test_compose_runs_the_server_locked_down`, `tests/image/test_compose.py::test_secrets_are_files_only_the_server_user_reads`, `tests/image/test_compose.py::test_init_is_pid_1_and_the_server_stops_promptly`.

## Residual risks

What the controls above leave open, and who has to handle it:

- **One account for everyone.** Over HTTP everyone who can sign in may do whatever the service account and the server's settings allow, and BookStack's audit log shows one user. Give the account only what every user of the server may do, and keep the server's logs as long as the audit log.
- **A steered model can use every grant it has.** Where a `delete` grant exists it can delete; where `write` exists it can overwrite pages. Recovery relies on the recycle bin and revisions: keep `RECYCLE_BIN_LIFETIME` above 0 and `REVISION_LIMIT` high enough.
- **Written content is not checked.** Text the model writes can carry instructions aimed at the next reader, human or model.
- **Tokens are not revoked at the server.** It checks signature and expiry, not Keycloak's sessions, so a user disabled in Keycloak keeps access until the access token expires. Keep the access token lifespan short.
- **Request bodies are not capped by the server.** A signed-in user can send a very large request body, which the server reads into memory before a tool's own limits apply. Cap the body size at the proxy.
- **The rate limit is shared.** One process has one bucket for all users, so one user can use it up for the others. BookStack's `API_REQUESTS_PER_MIN` counts the service account as a whole.
- **`list_images` without `page_id` reads BookStack's newest images and pages across the instance.** Which images inside the scope it shows near its bounds depends on how many lie outside, so a `name_contains` tuned to land near a bound tells a little about them. `list_images` with `page_id` avoids that.
- **Exports race moves.** A page moved into an item and out again between the checks before and after an export, or hidden from the API user and shown again, goes unchecked (see `src/bookstack_mcp/tools/export.py`).
- **The fetcher trusts public addresses.** A host behind a network-specific NAT64 prefix is not recognised, and a public address the network treats as internal is allowed. Limit the server's outgoing traffic at the firewall, or turn URL fetching off.
- **`BOOKSTACK_URL` may use plain http, and `BOOKSTACK_MCP_VERIFY_TLS=false` turns certificate checks off.** Both expose the token to the network path; use them for local testing only.
- **Registration and sign-in are Keycloak's.** Who may sign in, which clients may register and whether users must consent are realm settings with no test here.
- **Test fixtures run by tag.** The integration fixture (`tests/integration/compose.yml`) runs BookStack and MariaDB by tag, as the matrix picks BookStack's release by tag; it holds test data only.

## Deployment checklist

### The service account and its role

1. Create a BookStack user for the server alone, give it one role of its own and nothing else (never the Admin role), and create its API token. Do not use the token for anything else, so that the audit log shows this server's actions only.
2. Give the role only what every user of the server may do. The names are BookStack's permission names, as in `app/Permissions/Permission.php` (26.12):

| Permission | Needed for | Why |
| --- | --- | --- |
| `access-api` | every call | BookStack's API middleware refuses every request without it. |
| View on the shelves, books, chapters and pages it may read | reading | Grant it on those items' own permissions rather than role-wide, to keep the rest out of reach even of a stolen token. |
| `page-create-*`, `page-update-*`, `chapter-create-*`, `chapter-update-*` | writing pages and chapters | Only on the books it may write in; leave them out entirely for a read-only server. |
| `book-create-all`, `book-update-*`, `bookshelf-update-*` | the `structure` toolset | Only when that toolset is on. |
| `page-delete-*`, `chapter-delete-*` | moving pages and chapters, and `delete_item` | BookStack checks the delete permission on a page or chapter before moving it (`PageApiController::update`, `ChapterApiController::update`). Grant them only where the server may move or delete. |
| `book-delete-*`, `bookshelf-delete-*` | `delete_item` | Only where a `delete` grant (or `BOOKSTACK_MCP_ALLOW_DELETE`) is used. |
| `editor-change` | pages written as markdown | Without it a new page gets the instance's default editor. |
| `content-export` | `export`, and markdown views of HTML pages | The export endpoints refuse requests without it (`ContentExport` middleware); `read_page` then returns the stored HTML. |
| `revision-view-all` | `list_page_revisions`, `read_page_revision` (26.12) | Added in 26.05, which gave it to every role that could view pages then; a role created since needs it set. |
| `comment-create-all` | `add_comment` (`collab`) | `comment-update-own` or `comment-update-all` as well to archive threads. |
| `attachment-create-all` with page update | `add_attachment` (`files`) | BookStack checks both. |
| `image-create-all` with page update | `upload_image` (`files`) | BookStack checks both. |
| `image-update-own` or `image-update-all` | `update_image` (`files`) | From 26.12 also update permission on the image's page. |

Never grant `settings-manage`, `users-manage`, `user-roles-manage`, `restrictions-manage-all`, `restrictions-manage-own`, `content-import`, `templates-manage`, or the delete permissions for attachments, images and comments. No tool needs them, and with them a stolen token could change users, roles and permissions, read or empty the recycle bin (`settings-manage` with `restrictions-manage-all`), import content, or delete what the server never deletes.

### Token storage and rotation

- Keep the token out of the repository and out of shared configuration. For stdio, in the MCP client's configuration of the person who uses it; for HTTP, in `BOOKSTACK_TOKEN_ID_FILE` and `BOOKSTACK_TOKEN_SECRET_FILE`, files only the server's user may read (the compose example's `deploy/secrets/`, mode 400).
- Give the token an expiry date when you create it: BookStack's default is 100 years.
- Rotate it before it expires, when someone with access to the server's host or configuration leaves, and at once if it may have leaked: create a new token, replace the files or settings, restart the server, run `bookstack-mcp check`, then delete the old token in BookStack.

### BookStack settings

- `RECYCLE_BIN_LIFETIME` above 0 (default 30 days) or -1 where the server may delete: 0 destroys deleted items at once.
- `REVISION_LIMIT` (default 100) high enough to undo a run of edits, or `false` to keep every revision.
- `API_REQUESTS_PER_MIN` (default 180) at least `BOOKSTACK_MCP_REQUESTS_PER_MINUTE` plus 6 for `/health`.
- `BOOKSTACK_URL` over https unless BookStack runs on the same host, `BOOKSTACK_MCP_VERIFY_TLS` left on, and `BOOKSTACK_MCP_CA_BUNDLE` for a private CA.

### Server settings

- `BOOKSTACK_MCP_SCOPE` with ids, `write` only where writes are wanted, and `delete` only where everyone who can sign in may delete.
- `BOOKSTACK_MCP_READ_ONLY=true` for a server that only reads; `BOOKSTACK_MCP_ALLOW_DELETE` off unless deletes are wanted without a scope.
- `BOOKSTACK_MCP_TOOLSETS` with only the toolsets in use; `BOOKSTACK_MCP_URL_FETCH=false` when images need not come from URLs.
- `bookstack-mcp check` after every change.

### HTTP behind TLS

- Serve the public URL through a reverse proxy that terminates TLS, at the root of a host name of its own. Bind the server to loopback or a private network only, as the compose example does.
- The proxy passes the `Host` header on, or `BOOKSTACK_MCP_ALLOWED_HOSTS` names the host it sends instead.
- `FORWARDED_ALLOW_IPS` names the proxy's address only.
- The proxy caps request bodies, at about four thirds of `BOOKSTACK_MCP_MAX_UPLOAD_BYTES` plus 1 MB (base64), and can limit requests per client.
- MCP answers come as server-sent events: no response buffering at the proxy, and a read timeout of at least 300 seconds.
- Outgoing traffic from the server: BookStack and Keycloak, and the public internet only when URL fetching is on.

### The Keycloak realm

- **Who may sign in.** A realm of its own for the server, or sign-in restricted to the server's clients: everyone who can sign in gets the service account's access.
- **Audience.** A client scope with an audience mapper for the public URL (or `BOOKSTACK_MCP_OAUTH_AUDIENCE`), so that tokens for other applications are refused here. As an optional scope, name it in `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES`.
- **`sub`.** The built-in `basic` client scope kept as a default scope.
- **Client registration.** For dynamic registration (Keycloak 26.6 or later): keep the "Consent Required" policy, narrow "Trusted Hosts" to the hosts and redirect URIs of the clients you expect, and allow only the scopes needed in "Allowed Client Scopes". Otherwise turn anonymous registration off and create a client for each MCP client by hand.
- **Token lifespan.** Keep the access token lifespan short (Keycloak's default is 5 minutes): the server cannot revoke a token before it expires.

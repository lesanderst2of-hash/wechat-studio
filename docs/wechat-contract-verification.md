# WeChat API contract verification record

Status as of 2026-10-25: **verification complete.** Every endpoint below was
compared against the current official documentation on
`developers.weixin.qq.com` and carries a verdict of `match`,
`mismatch-fixed`, or `mismatch-open`. One observation remains open
(`show_cover_pic`, endpoint 4); it can only be settled by the controlled
live test. No connection-profile value was changed by this record: flipping
`api_contract_confirmed` stays an operator decision, for which this record
is the contract-side evidence.

## Method

- Implementation side: read directly from `wechat_studio/wechat_tokens.py`,
  `wechat_studio/wechat_api.py` and `wechat_studio/wechat_http.py`
  (request builders, per-path validation in the HTTPS transport, response
  consumers, error-code mapping), cross-checked against the in-memory wire
  fixture used by the tests.
- Official side: retrieval from this environment's fetch tool is blocked
  for `developers.weixin.qq.com` (attempted 2026-10-19 and 2026-10-25), so
  the official specs were obtained on 2026-10-25 through a live browser
  session reading the current pages. Two of the URLs recorded earlier had
  migrated to the `/doc/service/...` tree; the current URLs below are the
  ones checked. Third-party tutorials and SDK mirrors were not used as
  contract evidence.
- Comparison covered, per endpoint: HTTP method, path, query and body
  parameter names, required vs optional fields and their documented
  limits, response field names, and the documented error codes.
- A documented error code that a page does not list is not by itself a
  mismatch: the pages defer unlisted codes to the global error-code table.
  A code mapping below is only called a mismatch when a listed code
  contradicts it.

## Account acceptance note

Account-side permission evidence was sighted by the operator in the
account backend's permission tables on 2026-10-25: the credential
(`token` and `stable_token`) interfaces and the permanent/temporary
material interfaces are listed as permitted with daily quotas. The draft
interfaces do not appear as a category in those tables, so draft
permission remains unconfirmed until the controlled live test. This note
records operator-sighted backend evidence only; it is not an official
documentation citation and does not verify any wire detail below.

## Summary

| # | Endpoint | Capability | Verdict |
|---|----------|------------|---------|
| 1 | `POST /cgi-bin/stable_token` | `stable_token` | match |
| 2 | `POST /cgi-bin/material/add_material` | `cover_upload` | match |
| 3 | `POST /cgi-bin/media/uploadimg` | `inline_upload` | mismatch-fixed (image size cap) |
| 4 | `POST /cgi-bin/draft/add` | `draft_create` | mismatch-fixed (article field limits); one mismatch-open observation (`show_cover_pic`) |
| 5 | `POST /cgi-bin/draft/update` | `draft_update` | match |
| 6 | `POST /cgi-bin/draft/get` | `draft_read` | match |
| 7 | `POST /cgi-bin/draft/batchget` | `draft_list` | mismatch-fixed (`total_count` ceiling) |
| — | Error-code mapping | all | mismatch-fixed (40164 now distinct); rest match |

## Per-endpoint records

### 1. `POST /cgi-bin/stable_token` — capability `stable_token`

- Official doc URL (current; the previously recorded `offiaccount` URL has
  migrated):
  https://developers.weixin.qq.com/doc/service/api/base/api_getstableaccesstoken.html
- Official: POST, no query parameters. Body: `grant_type` (required,
  `"client_credential"`), `appid` (required), `secret` (required),
  `force_refresh` (optional boolean, default false). Response:
  `access_token`, `expires_in` (≤ 7200). Listed error codes include 40002,
  40013, 40125, 40164, 41002, 41004, 43002, 45009, 45011 and the 89503 /
  89506 / 89507 admin-confirmation family. Normal mode does not rotate the
  token on repeated calls within its validity.
- Implemented: `TokenManager.get_token` sends a POST with a JSON body of
  exactly `{grant_type: "client_credential", appid, secret,
  force_refresh: false}`; the HTTPS transport rejects any query/headers
  for this path and enforces the exact key set with `force_refresh`
  identically false, so a forced refresh can never be sent. Response
  consumed: `access_token` (string), `expires_in` (positive int, locally
  capped at 7200 by default); any present non-zero `errcode` fails the
  request. The token is cached in memory only, never persisted.
- Verdict: **match.**

### 2. `POST /cgi-bin/material/add_material` — capability `cover_upload`

- Official doc URL (current; the previously recorded `offiaccount` URL has
  migrated):
  https://developers.weixin.qq.com/doc/service/api/material/permanent/api_addmaterial.html
- Official: POST with query `access_token` (required) and `type` (required:
  image/voice/video/thumb). Body is `multipart/form-data` with a `media`
  part (required) and an optional `description` object (video only).
  Image limit 10 MB (bmp/png/jpeg/jpg/gif). Response: `media_id`, and
  `url` for images. Listed error: 40007 (invalid media_id); other codes
  defer to the global table.
- Implemented: `WechatAPIAdapter.upload_media` sends `access_token` and
  `type=image` as the only query parameters and a single `media` multipart
  part (filename `image.png`, content type `image/png`, PNG bytes only,
  ≤ 5 MB). PNG-only and the 5 MB cap are local restrictions inside the
  documented envelope (png is a documented format; 5 MB < 10 MB), not
  deviations. `description` is never sent because this client uploads
  images only. Response consumed: `media_id` (required), `url` (optional
  in wire mode).
- Verdict: **match.**

### 3. `POST /cgi-bin/media/uploadimg` — capability `inline_upload`

- Official doc URL (located in the official index during this pass):
  https://developers.weixin.qq.com/doc/service/api/material/permanent/api_uploadimage.html
- Official: POST with query `access_token`. Body is `multipart/form-data`
  with a `media` part (required). Images must be jpg/png and **below
  1 MB**; the upload does not consume the material-library image quota.
  Response: `url` (plus `errcode`/`errmsg`). Listed errors: 40005
  (invalid file type), 40009 (invalid image size).
- Implemented: same multipart shape as `add_material`, the only query
  parameter is `access_token`; response consumed: `url` (required); no
  `media_id` is expected — the adapter records a local inline reference
  instead. PNG-only is inside the documented format set.
- Mismatch found and fixed: the client previously accepted inline images
  of up to 5 MB (the permanent-material cap) although the documented
  uploadimg limit is below 1 MB, so it could emit requests the platform
  must reject with 40009. `upload_media` now rejects inline assets of
  1,000,000 bytes or more with `InvalidPayload` before any dispatch, and
  the HTTPS transport's multipart validation applies the same sub-1 MB
  bound to this path only (permanent material keeps the 5 MB local cap).
  Tests: `test_wechat_api.WechatAPITests.
  test_inline_upload_rejects_one_megabyte_but_cover_may_be_larger`,
  `test_wechat_http.WechatHTTPTests.
  test_inline_upload_rejects_images_of_one_megabyte_or_more`.
- Verdict: **mismatch-fixed.**

### 4. `POST /cgi-bin/draft/add` — capability `draft_create`

- Official doc URL:
  https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html
- Official: POST with query `access_token`. Body: `articles` (array,
  required). Each article: `article_type` (optional; `news` default,
  `newspic` for image posts), `title` (required, ≤ 32 chars), `author`
  (optional, ≤ 16 chars), `digest` (optional, ≤ 120 chars, single-article
  only), `content` (required HTML, < 20000 chars and < 1 MB, no JS; image
  URLs must come from uploadimg), `content_source_url` (optional, ≤ 1 KB),
  `thumb_media_id` (optional but required when `article_type` is `news`;
  must be a permanent media_id), `need_open_comment` and
  `only_fans_can_comment` (optional numbers 0/1, default 0), plus
  `image_info` / `cover_info` / `product_info` for image posts and
  cropping/products. Response: `media_id` (≤ 128 chars). Listed errors:
  53404/53405/53406 (product-related).
- Implemented: JSON body `{"articles": [<article>]}` — exactly one article
  per call — with `access_token` as the only query parameter. `article_type`
  is never sent, so the documented default (`news`) applies; the local
  validator therefore always requires `thumb_media_id`, which is exactly
  the documented requirement for news articles. `image_info`,
  `cover_info` and `product_info` are not produced (this client writes
  text articles only), which the contract permits. Response consumed:
  `media_id`. The local DTO additionally requires every field to be
  present and non-empty (including the officially optional `author` and
  `digest`): a stricter local shape that never emits a documented-invalid
  request, not a wire deviation.
- Mismatch found and fixed: the local field limits were looser than the
  documented ones — title was allowed to 64 chars (documented ≤ 32),
  author to 64 (documented ≤ 16), content had no character bound
  (documented < 20000 chars; the existing 400 KB byte cap only bounds
  bytes), and `content_source_url` had no length bound (documented
  ≤ 1 KB). `_article` in `wechat_api.py` now enforces title ≤ 32,
  author ≤ 16, content < 20000 chars, and `content_source_url` ≤ 1024
  bytes; the digest bound (≤ 120) already matched. Test:
  `test_wechat_api.WechatAPITests.
  test_article_field_limits_match_official_contract` (over-limit cases
  rejected; at-limit title/author accepted and round-tripped).
- Open observation (`show_cover_pic`): the local article DTO requires a
  `show_cover_pic` 0/1 field on writes, and the wire read path requires it
  to be present in `draft/get` responses. The current official field
  lists for `draft/add`, `draft/update` and `draft/get` do **not** include
  `show_cover_pic`. The pages do not state that the article object is
  closed or that undocumented fields are rejected, so this is not an
  established contradiction; removing the field would ripple through the
  readback normalization and the journal, and cannot be justified from
  the documentation alone. Left unchanged; the controlled live test
  (first real `draft/add` / `draft/get` exchange) settles whether the
  platform accepts it on writes and returns it on reads.
- Verdict: **mismatch-fixed** (field limits); **mismatch-open**
  observation for `show_cover_pic` as detailed above.

### 5. `POST /cgi-bin/draft/update` — capability `draft_update`

- Official doc URL:
  https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html
- Official: POST with query `access_token`. Body: `media_id` (required),
  `index` (number, required, first article is 0), `articles` — a single
  article **object**, not an array — with the same fields as `draft/add`.
  Response: `errcode`/`errmsg`. Listed errors include 40114 (invalid
  index), 41039 (invalid content_source_url), 45166 (invalid content),
  53404/53405/53406, 88000 (without comment privilege).
- Implemented: JSON body `{"media_id", "index": 0, "articles": <article>}`
  where `articles` is a single article object with the same field set and
  (after the endpoint-4 fix) the same documented limits as `draft/add`.
  Response consumed: `errcode` must be present and equal to 0.
- Verdict: **match** (the single-object `articles` shape, a historically
  easy detail to get wrong, is implemented and fixture-tested as an
  object).

### 6. `POST /cgi-bin/draft/get` — capability `draft_read`

- Official doc URL:
  https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_getdraft.html
- Official: POST with query `access_token`. Body: `media_id` (required).
  Response: `news_item` (array) whose articles carry the `draft/add`
  fields plus `url` (a temporary draft link). Listed error: 40007
  (invalid media_id).
- Implemented: JSON body `{"media_id"}`. Response consumed: `news_item`,
  required to contain exactly one article — this client only creates
  single-article drafts, so the bound matches its own data model;
  read-side extension fields in the returned article (such as `url`) are
  tolerated but never flow back into a write DTO.
- Verdict: **match** (with the `show_cover_pic` read-side observation
  recorded under endpoint 4).

### 7. `POST /cgi-bin/draft/batchget` — capability `draft_list`

- Official doc URL:
  https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_batchget.html
- Official: POST with query `access_token`. Body: `offset` (number,
  required), `count` (number, required, 1–20), `no_content` (optional
  number, default 0). Response: `total_count`, `item_count`, and `item[]`
  entries with `media_id`, `content.news_item` (as in `draft/get`,
  including `url`) and `update_time`. Only error 0 is listed.
- Implemented: JSON body `{"offset", "count", "no_content"}` with `count`
  restricted to 1–20 locally; `no_content` is 0 for content listings and
  1 for identity scans. Response consumed: `total_count`, `item_count`,
  and `item[]` entries with `media_id`, `update_time`, and (when
  `no_content` is 0) `content.news_item`, with consistency checks between
  `item_count`, the items returned and the requested window.
- Mismatch found and fixed: `list_drafts` additionally rejected any
  response whose `total_count` exceeded a hardcoded 2000. The contract
  caps only the per-call `count` (≤ 20); `total_count` is a reported
  total with no documented ceiling, so a legitimate account with more
  than 2000 drafts would have failed validation. The ceiling is removed
  (non-negative integer and the consistency checks remain). Scan-level
  bounds are unchanged and are a different mechanism: `_identity_scan`
  bounds totals by the operator profile's `max_scan_items`, and the
  mock-mode `_scan` keeps its 2000 loop guard. Test:
  `test_wechat_live_adapter.UnifiedWechatHTTPTests.
  test_list_drafts_accepts_reported_total_above_legacy_bound` (a
  `total_count` of 5000 is accepted through the full HTTPS stack).
- Verdict: **mismatch-fixed.**

## Error-code handling

Implemented in `wechat_api.WechatAPIAdapter._authorized_call` and
`wechat_tokens.TokenManager._response`; the HTTPS transport strips
`errmsg` and returns only the numeric code, so platform text never
crosses the adapter boundary.

- `40001`, `40014`, `42001` — token invalid/expired: the cached token is
  invalidated; reads may retry once with a fresh token, writes are never
  replayed automatically. None of the seven pages lists these codes, and
  none contradicts them (the pages defer to the global error table, where
  these are the token-invalid family). **Match.**
- `40007` — mapped to `DraftNotFound`. The `draft/get` page lists exactly
  this code for an invalid media_id, and the `add_material` page lists it
  with the same meaning. **Match.**
- `45009` — mapped to `UploadFailure` (quota). The `stable_token` page
  lists 45009 as the daily quota limit; globally it is the API frequency
  limit. **Match.**
- `40164` — calling IP not in the whitelist, listed explicitly on the
  `stable_token` page (with 89503/89506/89507 as the related
  admin-confirmation family). Previously this collapsed into the generic
  failures (`TokenRequestFailed` at the token layer,
  `WechatAPIRejected`/`WechatNotDispatched` at the API layer), which
  points an operator at credentials or quotas when the actual remedy is
  a whitelist change. **Mismatch, fixed:** a dedicated
  `IPNotWhitelisted` error (fixed code `wechat_ip_not_whitelisted`) is
  now raised by the token manager for a 40164 token response and by the
  adapter for a 40164 from any authorized call; it is not masked as a
  dispatch failure, and a write rejected with it is journaled `failed`
  (nothing was committed remotely, so the operation stays retryable
  after the whitelist is fixed) rather than `unknown`. Tests:
  `test_wechat_tokens.TokenManagerTests.
  test_ip_not_whitelisted_is_a_distinct_diagnosable_failure`,
  `test_wechat_live_adapter.UnifiedWechatHTTPTests.
  test_ip_not_whitelisted_from_token_endpoint_is_distinct` and
  `test_ip_not_whitelisted_from_write_is_distinct_and_retryable`.
- Any other non-zero `errcode` — mapped to a fixed-code rejection
  (`WechatAPIRejected` / `TokenRequestFailed`). Listed page-specific
  codes not otherwise mapped (e.g. 40005/40009 upload validation, 40114,
  45166, 53404–53406 product errors, 88000) therefore surface as fixed
  rejections with no platform text attached; the product-related codes
  cannot occur because this client never sends `product_info`.

## What remains open

1. `show_cover_pic` (endpoint 4): undocumented in the current field
   lists, implemented locally, not established as rejected. Settled by
   the controlled live test, not by documentation.
2. Draft permission is an account-side question (see the acceptance note
   above); no wire detail in this record confirms or denies it.
3. `api_contract_confirmed` in the connection profile was **not** flipped
   by this batch. With this record complete, the contract half of the
   standing blocker `current_official_contract_and_account_acceptance_
   not_verified` has its evidence; retiring the blocker and flipping the
   confirmation remain operator/parent decisions.

## Addendum (2026-10-26): live-response header finding

The controlled live run exposed a response-side detail that no
documentation page states and the comparison above did not cover:
`api.weixin.qq.com` answers with the header
`Content-Type: application/json; encoding=utf-8` — an `encoding`
parameter where the standard spelling is `charset`. The HTTPS
transport's strict content-type check accepted only the `charset`
spelling, so it rejected every real response as `ResultUnknown`; the
token manager masked that as a generic token-request failure and the
adapter again as `wechat_request_not_dispatched`, which is why the
first live attempts failed end-to-end despite valid credentials (a raw
client succeeded against the same account minutes earlier). The check
now accepts `(?:charset|encoding)=utf-8` and still rejects other
charsets and other media types; a regression test
(`test_wechat_encoding_parameter_content_type_is_accepted`) pins the
real header, and `encoding=gbk` stays rejected alongside
`charset=gbk`.

A second, stacked live failure sat behind the first: every WeChat
response is `Connection: close`, and http.client closes the connection
as soon as such a response begins — before the body is read — and
again when the completing read finishes the body. The deadline
socket's `close()` closed the raw socket immediately, so the
transport's next operation (re-arming the deadline before a read)
failed with `EBADF` on a real socket; the memory wire could not show
it because its fake socket tolerates operations after close. The
socket now defers a connection close while a response stream is open
and releases the raw socket when the stream closes, and the body read
loop stops once a known Content-Length is satisfied instead of
re-arming the deadline on the closed socket. Two regression tests pin
this with a strict memory socket that raises EBADF after close, like
a real one (`test_connection_close_does_not_close_raw_socket`,
`test_real_socket_close_semantics_do_not_break_reads`).

A third live failure sat behind the second, on a different endpoint
family: `draft/batchget` answers `Content-Type: text/plain` with a JSON
body (observed live 2026-10-26), while the token endpoints answer
`application/json`. The content-type check therefore rejected every
draft call as `ResultUnknown` even with valid credentials, a working
token and an existing draft permission (a raw client confirmed the
account side by returning `200 {"item":[],"total_count":0,
"item_count":0}` minutes earlier). The check now accepts
`text/plain` alongside `application/json`, with the same optional
`(?:charset|encoding)=utf-8` parameter and the same rejection of other
charsets; the body is still decoded as strict JSON either way. A
regression test (`test_text_plain_content_type_is_accepted`) pins the
real batchget response, and `text/plain; charset=gbk` stays rejected.
With this fix the gated `wechat-live list-drafts` call succeeded
end-to-end against the real account on 2026-10-26, returning
`{"total_count": 0, "item_count": 0, "item": []}` — the draft
permission exists for this personal, uncertified account.

A fourth live failure sat in the media path: `material/add_material`
answers with `"url":"http://mmbiz.qpic.cn/..."` — plain http, observed
live 2026-10-26. The wire-mode media-URL check required an https URL,
so `upload_media` raised `ResultUnknown` after WeChat had already
accepted the file and issued a media_id (a raw client confirmed the
account side by returning 200 with a media_id and the http url). The
check now accepts both http and https for the two WeChat media hosts
(mmbiz.qpic.cn, mmbiz.qlogo.cn) with the same hygiene rules (no
userinfo, fragment or control characters); other hosts and schemes
stay rejected. A regression test
(`test_media_url_wire_accepts_wechat_http_and_https_hosts`) pins the
accepted and rejected shapes. Note the operational consequence of the
masking: the server-side upload had already committed, so the account
gained an unrecorded permanent material; the journal's same-bytes
idempotency guard then correctly refuses to re-upload identical bytes
under a new operation id, so a retry after such a fix must use a
different test image.

A fifth live failure was local, in the draft DTO validation: the
official contract makes `content_source_url` optional (an empty
string means no source link), but the generic payload validator
treated every `content_source_url` value as a URL that must pass the
https check, so a draft with `""` failed `InvalidPayload` before any
network call — and the same check in the readback path would have
rejected real source-less drafts returned by `draft/get`. The field
is now excluded from the generic pass and checked explicitly in
`_article`: non-string or over 1 KB is rejected, a non-empty value
must be a safe https URL, and `""` is accepted. Regression tests
(`test_create_accepts_empty_content_source_url`,
`test_create_rejects_non_https_content_source_url`) pin both sides.

Live finding on `show_cover_pic` (2026-10-26, controlled create):
`draft/add` accepted the article with `"show_cover_pic": 1` and created
the draft, but `draft/get` returns `"show_cover_pic": 0` — the sent
value is not preserved for this account. Every other field round-trips
exactly (verified by a direct get against the created draft). The
local DTO keeps the field (it is part of the official article shape),
but a strict sent-vs-readback comparison therefore reports a mismatch
on this field alone and leaves the create operation "unknown" even
though the draft exists. How the product should treat the field
(send-only with the drift surfaced in the readback report, tolerant
comparison, or always sending 0) is an open decision recorded on the
go-live issue; the controlled test completes with a second create
sending 0, which round-trips.

Decision on `show_cover_pic` (2026-10-26, operator): the field is
**send-only**. The authored value is sent as-is; a readback difference
on this field alone is reported as *drift*, never as a mismatch.
Implemented in `readback.compare_draft`: reports (now
`draft-readback-v3`) carry a `drift` list; a `show_cover_pic`
difference lands there with its expected/observed flag values, while
`differences`/`matched` are unaffected. Drift flows into create/update
receipts through the embedded readback report, so it stays visible to
the operator. Regression coverage:
`test_show_cover_pic_drift_is_surfaced_not_blocking` (drift-only match,
and drift still reported when another field blocks).

Live findings on readback forms (2026-10-26, first real article —
the controlled test payloads carried no in-content images or anchors,
so these three forms only surfaced with real content; all three left
the create operation "unknown" until `readback.compare_draft` learned
them):

1. **Image URL spelling.** `add_material` returns an
   `http://mmbiz.qpic.cn/<kind>/<token>/0` URL for a permanent
   material; `draft/batchget` returns the same asset as
   `https://mmbiz.qpic.cn/<kind>/<token>/640?wx_fmt=png`. The asset
   identity is the token path: `readback` now canonicalizes mmbiz
   image URLs (http accepted for the two mmbiz hosts only, scheme
   normalized to https, trailing rendition-size segment and query
   dropped). A different token still mismatches; non-mmbiz http
   images still fail closed.
2. **`data-src` serialization.** Readback content carries the image
   address under `data-src` with no `src` attribute. `readback`
   accepts `data-src` on `<img>` as the image source; a conflicting
   `src`/`data-src` pair fails closed. The adapter's own read path
   rejected the same form (`_article` validation has no `data-src`
   attribute), which made every `draft/get` of a content-bearing
   draft return `result_unknown` and blocked receipt verification
   independently of the comparison; `_read_article` now validates
   with `read_mode=True`, under which `_APIHTML` checks `data-src`
   exactly like `src` (the write path still rejects it).
3. **External anchors stripped at ingestion.** A citation anchor to
   an external site is gone in readback; its visible text is
   preserved verbatim. `readback` unwraps external anchors (both
   sides) and reports the per-side counts as drift
   (`field: "links"`, `reason: "external_anchors_unwrapped"`),
   visible in receipts but never blocking; anchors to
   `mp.weixin.qq.com` and all anchor text stay strictly compared.
   The journal inspector's report validator accepts the new drift
   entry with its expected count bound to the payload's own
   unwrapped count (the observed count describes the server payload
   and is not locally derivable; `observed_raw` is likewise checked
   for hash shape only, as the server's raw serialization differs
   from the sent payload exactly by these forms).

Regression coverage: `test_wechat_live_readback_forms_match`,
`test_mmbiz_renditions_match_but_a_different_asset_does_not`,
`test_http_non_mmbiz_and_external_images_still_fail_closed`,
`test_conflicting_src_and_data_src_fail_closed`,
`test_wechat_internal_links_stay_strict`,
`test_external_anchor_drift_receipt_is_valid_but_forged_count_is_not`,
`test_readback_serialization_forms_still_verify`.

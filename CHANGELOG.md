# CHANGELOG


## v0.21.0 (2026-12-31)

### Bug Fixes

- Cover converted files in the processing overviews, and find items by tag in the token search
  ([#57](https://github.com/Krande/shelf/pull/57),
  [`7ecabc5`](https://github.com/Krande/shelf/commit/7ecabc522c0c71c40afa7ef3abc2d5002acd156b))

- Keep both edits when two people save the same item or note
  ([#51](https://github.com/Krande/shelf/pull/51),
  [`99cbd81`](https://github.com/Krande/shelf/commit/99cbd8184a6baed0c73d48e0696a2f33dd419766))

- Keep pinned standards, same-named files and left-out files from disappearing
  ([#41](https://github.com/Krande/shelf/pull/41),
  [`41048ec`](https://github.com/Krande/shelf/commit/41048ec86bffee466f0921322010d74a42af97d5))

- **api**: Keep a limited API token inside its limits on every route
  ([#42](https://github.com/Krande/shelf/pull/42),
  [`ef99b5c`](https://github.com/Krande/shelf/commit/ef99b5c62bf48cd5fc80cb8883b5fb0e8e4e129f))

- **api**: Keep simultaneous folder moves from creating a loop
  ([#49](https://github.com/Krande/shelf/pull/49),
  [`be9c894`](https://github.com/Krande/shelf/commit/be9c894893a15261a9dbe4e34881e9949fa2ceb8))

- **auth**: Require a verified email to link OIDC identities or bootstrap admin
  ([#37](https://github.com/Krande/shelf/pull/37),
  [`df292a0`](https://github.com/Krande/shelf/commit/df292a0159215bc5b3e794142906f3f712ecc84b))

- **deps**: Update vulnerable Python packages, and fix GPU OCR loading and its text layer
  ([#46](https://github.com/Krande/shelf/pull/46),
  [`e1ff0cf`](https://github.com/Krande/shelf/commit/e1ff0cf15c8ae0619ffb16812184c5df1f5159a3))

- **library**: Add a document to a collection without touching its others
  ([#43](https://github.com/Krande/shelf/pull/43),
  [`96651b0`](https://github.com/Krande/shelf/commit/96651b0c3e8ff8711e61267ecbd9d7b5e3c4df15))

- **ocr**: Fail a GPU OCR run in which no page succeeded
  ([#44](https://github.com/Krande/shelf/pull/44),
  [`8729921`](https://github.com/Krande/shelf/commit/8729921bf0a3c7cc1cdaec809992c86214fc5bfe))

- **reader**: Put find marks and text on their words on rotated pages
  ([#50](https://github.com/Krande/shelf/pull/50),
  [`e5aff16`](https://github.com/Krande/shelf/commit/e5aff1680a5c542f61eaf66248ffd6852996fafd))

- **reader**: Put link boxes on their links on rotated and cropped pages
  ([#52](https://github.com/Krande/shelf/pull/52),
  [`5f1f59f`](https://github.com/Krande/shelf/commit/5f1f59f48fa9d32dd6395939fdbe9dc78c9fd5da))

- **security**: Refuse a built-in, empty or blank session secret on public addresses
  ([#53](https://github.com/Krande/shelf/pull/53),
  [`79f00f1`](https://github.com/Krande/shelf/commit/79f00f1c34bce6f8f64f1ab19ba7f1c0bd4859b5))

- **uploads**: Keep finished uploads, and copy renderings with an item
  ([#40](https://github.com/Krande/shelf/pull/40),
  [`005ca1f`](https://github.com/Krande/shelf/commit/005ca1f294fda5c4de3b6b49547d349f8ce65c4e))

- **web**: Keep typed values, tags and note drafts, and sanitise note HTML
  ([#39](https://github.com/Krande/shelf/pull/39),
  [`475d32e`](https://github.com/Krande/shelf/commit/475d32ef6fbf26dfb5522cfda82e4558f12ceaf6))

- **web**: Update packages with known vulnerabilities, with pdf.js 6
  ([#47](https://github.com/Krande/shelf/pull/47),
  [`f7be8b9`](https://github.com/Krande/shelf/commit/f7be8b916a02834b49be46bbe4aa0c22a24cbf1f))

- **worker**: Retry killed OCR runs, and recover when the queue loses its data
  ([#55](https://github.com/Krande/shelf/pull/55),
  [`1685abe`](https://github.com/Krande/shelf/commit/1685abe81e28cd79abe11e266e732773f2213c47))

### Chores

- Pin Playwright to 1.66.1 ([#38](https://github.com/Krande/shelf/pull/38),
  [`973d3f3`](https://github.com/Krande/shelf/commit/973d3f395ee1cf27df8f951734380231babb5444))

- **ci**: Pin actions to commit hashes ([#48](https://github.com/Krande/shelf/pull/48),
  [`1604b60`](https://github.com/Krande/shelf/commit/1604b60faa82cac15b1321955fa4f90c3bc8d18f))

### Features

- Add a command that reports stored files no database row names
  ([#56](https://github.com/Krande/shelf/pull/56),
  [`40a3d19`](https://github.com/Krande/shelf/commit/40a3d19d31e8125186ca73963c15bbfea229858c))

- **library**: Upload files by dropping them on a collection
  ([#58](https://github.com/Krande/shelf/pull/58),
  [`5488bc9`](https://github.com/Krande/shelf/commit/5488bc91addc413182b17edfcd79d46405a0b8c6))


## v0.20.1 (2026-12-21)

### Bug Fixes

- Delete attachment objects on permanent item delete; confine worker derivation keys
  ([#36](https://github.com/Krande/shelf/pull/36),
  [`2aea453`](https://github.com/Krande/shelf/commit/2aea453646b533ce888bc13411ea5e325f8da5af))

- Publish processing jobs after commit; make dev login opt-in
  ([#35](https://github.com/Krande/shelf/pull/35),
  [`1529105`](https://github.com/Krande/shelf/commit/152910529e2d006d2f0dc62e42637704faaf02ba))


## v0.20.0 (2026-12-20)

### Chores

- Remove redundant backend and frontend tests ([#33](https://github.com/Krande/shelf/pull/33),
  [`baed1aa`](https://github.com/Krande/shelf/commit/baed1aabf3a4e2c82944d95fb9735f0a3e94e267))

- **ci**: Run pr-review on pull_request and tag-on-merge on push, deputy v0.13.0
  ([#34](https://github.com/Krande/shelf/pull/34),
  [`eb71914`](https://github.com/Krande/shelf/commit/eb71914cc6228b7c495181d05c1c96ad18fc2727))

### Features

- Report failures as GitHub/Forgejo issues (off by default)
  ([#32](https://github.com/Krande/shelf/pull/32),
  [`36cbbe2`](https://github.com/Krande/shelf/commit/36cbbe200c76e0973fb1dcf24249ea3f97be9ada))


## v0.19.0 (2026-11-20)

### Features

- Open by file hash, SHELF_FRAME_ANCESTORS, shared resolve lookup
  ([#31](https://github.com/Krande/shelf/pull/31),
  [`7d75fbe`](https://github.com/Krande/shelf/commit/7d75fbea609da393f9f0e73eda9c2f99496d1372))


## v0.18.0 (2026-10-01)

### Features

- Convert Word, PowerPoint, spreadsheet and image uploads to PDF
  ([#28](https://github.com/Krande/shelf/pull/28),
  [`3837b9a`](https://github.com/Krande/shelf/commit/3837b9a7051a68d6f0a6fc889589b2ab5d89edaf))


## v0.17.0 (2026-10-01)

### Features

- Re-importable archives, whole-space download, versioned index.json
  ([#27](https://github.com/Krande/shelf/pull/27),
  [`b9f38aa`](https://github.com/Krande/shelf/commit/b9f38aa103a2388b496c8ddc6c05e27eedf35a42))


## v0.16.2 (2026-10-01)

### Bug Fixes

- **export**: Stream PDF ZIP downloads instead of building them in memory
  ([#26](https://github.com/Krande/shelf/pull/26),
  [`050eeb3`](https://github.com/Krande/shelf/commit/050eeb3c31673aac6bd74dfca33b89ccae4e31b4))


## v0.16.1 (2026-10-01)

### Bug Fixes

- **export**: Include subcollections when downloading a collection's PDFs
  ([#25](https://github.com/Krande/shelf/pull/25),
  [`affc246`](https://github.com/Krande/shelf/commit/affc2465f419b2c2634a181aadb69d00cc5812ad))


## v0.16.0 (2026-10-01)

### Features

- Admin audit log, uploader info, resizable panels, and a floating edit form
  ([#24](https://github.com/Krande/shelf/pull/24),
  [`2e558c0`](https://github.com/Krande/shelf/commit/2e558c0c1ea9c0c681248f80ca4334c733dab064))


## v0.15.0 (2026-09-30)

### Features

- **search**: Search a standard by designation, and opt into any metadata field
  ([#23](https://github.com/Krande/shelf/pull/23),
  [`20cc98f`](https://github.com/Krande/shelf/commit/20cc98ff70661f4b460ceb6b6659461e4ab0d881))


## v0.14.2 (2026-09-30)

### Bug Fixes

- **preflight**: Refuse to serve a database schema older than the build
  ([#22](https://github.com/Krande/shelf/pull/22),
  [`8bd811e`](https://github.com/Krande/shelf/commit/8bd811e0a6834d201a778d72a209419c9f787e94))


## v0.14.1 (2026-09-30)

### Bug Fixes

- **release**: Stage the README rewrites instead of uploading them as release assets
  ([#21](https://github.com/Krande/shelf/pull/21),
  [`c01a138`](https://github.com/Krande/shelf/commit/c01a13811d929146e30023a0a59a46c24c716d2d))


## v0.14.0 (2026-09-30)

### Features

- Space and collection profiles, and OCR'd downloads through the API and CLI
  ([#20](https://github.com/Krande/shelf/pull/20),
  [`5254bb8`](https://github.com/Krande/shelf/commit/5254bb850b457bfcadad41ffc448e233e42d05bf))


## v0.13.0 (2026-09-30)

### Features

- Manual item type, Space/Collection library columns, and editable API tokens
  ([#19](https://github.com/Krande/shelf/pull/19),
  [`2e17cb5`](https://github.com/Krande/shelf/commit/2e17cb5dd84d64848eae0b8432571ae0b95d7e63))


## v0.12.0 (2026-09-30)

### Features

- Reader details drawer, generated README figures, and a user-facing README
  ([#18](https://github.com/Krande/shelf/pull/18),
  [`db36767`](https://github.com/Krande/shelf/commit/db367677f69984c094c7f552c36db91731b85d8e))


## v0.11.1 (2026-09-29)

### Bug Fixes

- **search**: Match metadata word by word ([#17](https://github.com/Krande/shelf/pull/17),
  [`4379565`](https://github.com/Krande/shelf/commit/4379565c90b291574f9139f74f56cfa8495d0b08))


## v0.11.0 (2026-09-29)

### Features

- **cli**: Search PDF text and browse hits in a terminal UI
  ([#16](https://github.com/Krande/shelf/pull/16),
  [`8c3cae9`](https://github.com/Krande/shelf/commit/8c3cae9654c92ad83a2504d5e6648fbb5d533c33))


## v0.10.2 (2026-09-25)

### Bug Fixes

- **image**: Restore the system CA bundle, and drop 455 MB while there
  ([#14](https://github.com/Krande/shelf/pull/14),
  [`806208a`](https://github.com/Krande/shelf/commit/806208ab7c59dc4491231b77911c22f06bc2fa29))


## v0.10.1 (2026-09-25)

### Bug Fixes

- **deps**: Build the images from pixi.lock, the one place versions are decided
  ([#13](https://github.com/Krande/shelf/pull/13),
  [`36055ee`](https://github.com/Krande/shelf/commit/36055eecc719fc5dd6c5adbf99837e2091f46afc))


## v0.10.0 (2026-09-25)

### Features

- **search**: Search every space you can read, with a session-return and title-alignment fix
  ([#12](https://github.com/Krande/shelf/pull/12),
  [`f2347d2`](https://github.com/Krande/shelf/commit/f2347d25df4e6bf7b2409e995e00fe5d7cc94389))


## v0.9.1 (2026-09-21)

### Bug Fixes

- **account**: Send Settings's "Switch user" to the provider, not a list
  ([#11](https://github.com/Krande/shelf/pull/11),
  [`902a573`](https://github.com/Krande/shelf/commit/902a573ede1e0afc0c6b8dfe2155b07d066769b9))


## v0.9.0 (2026-09-18)

### Features

- **perf**: Make the PDF reader usable on long documents, and adopt pdf.js's viewer controls
  ([#10](https://github.com/Krande/shelf/pull/10),
  [`6b06607`](https://github.com/Krande/shelf/commit/6b0660766e9154e871d1b0700349a7e94b5d2cdd))


## v0.8.0 (2026-09-18)

### Bug Fixes

- **items**: Annotate the descendant-collection query's return type
  ([`3a27c4f`](https://github.com/Krande/shelf/commit/3a27c4f1a81f351c9bd8c76508f58eb12c23df68))

- **library**: Drop the collection filter when switching space
  ([`5851566`](https://github.com/Krande/shelf/commit/58515662a883d71fe2731843f18e715ed389191a))

- **library**: Make column widths real, and keep the scope filter in place
  ([`58dbc7e`](https://github.com/Krande/shelf/commit/58dbc7e701dd67549f4fc89bfc6f3ef76706d3d3))

- **reader**: Stop a stale ?page= reclaiming the view, and tame wheel zoom
  ([`0069791`](https://github.com/Krande/shelf/commit/0069791ee64d7cd536ddc25c17f461e9a3047d19))

- **reader**: Stop the find highlight re-scrolling on every re-render
  ([`e801d5f`](https://github.com/Krande/shelf/commit/e801d5fabf51ddf379cd8d8a50f97853a206ea23))

- **tests**: Run the suite against its own database
  ([`098613a`](https://github.com/Krande/shelf/commit/098613a556a6dd3394d573cc0e224361b6babc02))

### Features

- **library**: Copy a selection to another space, and choose where it lands
  ([`8df0085`](https://github.com/Krande/shelf/commit/8df0085ec6554592259e6dbf2cb5989227475886))

- **library**: Download a collection's PDFs as one zip
  ([`9429b84`](https://github.com/Krande/shelf/commit/9429b84d504afe005f365f9b0400a822fe6c69f8))

- **library**: Drag documents onto a collection to file them
  ([`f684bd4`](https://github.com/Krande/shelf/commit/f684bd41b491f892fdb7ecfbe793800fa5399925))

- **library**: Nest new collections, and label subcollections by path
  ([`913a507`](https://github.com/Krande/shelf/commit/913a507b782cd1b5439545026895338ec08e0aab))

- **library**: Nest the subcollection section, and open it on a sparse folder
  ([`bb75a5c`](https://github.com/Krande/shelf/commit/bb75a5c9a583978e8cc9e14354e7403caf04a985))

- **library**: Resizable columns, and a shortcuts reference in the header
  ([`982b6ff`](https://github.com/Krande/shelf/commit/982b6ffc416362f8ef4535d94eee34a1a824e23c))

- **library**: Show a collection's subcollection documents below its own
  ([`79e0e58`](https://github.com/Krande/shelf/commit/79e0e5889cbce1150d6e366a2db80e6eb4fcac50))

- **search**: Open the PDF from a search result, not the record
  ([`0148691`](https://github.com/Krande/shelf/commit/01486910560038fdf5698d6cb76a4278fd3b2be7))


## v0.7.0 (2026-09-17)

### Bug Fixes

- **release**: Bump the CLI version with the rest
  ([`dc382ed`](https://github.com/Krande/shelf/commit/dc382eddeb33d7d1fbe3cc8cf4e199303e497c30))

- **ui**: Keep the header and space rows inside a phone viewport
  ([`2fa594e`](https://github.com/Krande/shelf/commit/2fa594eb59e6362636ae3a03b8fc63195c06da26))

### Features

- **admin**: Edit a user display name
  ([`9d0aadd`](https://github.com/Krande/shelf/commit/9d0aadd194459bf634a5818143b51f9faf5a690e))

- **library**: Multi-PDF upload, and open a document from the list
  ([`8c0d6f2`](https://github.com/Krande/shelf/commit/8c0d6f2650c02ffeff8fb5a448b9c160bf967c92))

- **reader**: Follow the hyperlinks inside a PDF
  ([`e4b2713`](https://github.com/Krande/shelf/commit/e4b2713b1d932a2f58f0510f0098671f9921f4c6))


## v0.6.0 (2026-09-16)


## v0.5.0 (2026-09-15)

### Bug Fixes

- **auth**: Make the link prompt per-provider and handle provider errors
  ([`d0f22ec`](https://github.com/Krande/shelf/commit/d0f22ec85a4dbe10e06746c27e42f578ec31143d))

- **worker**: Start on Windows
  ([`01986cf`](https://github.com/Krande/shelf/commit/01986cfbdf20810eb16b1961554b8a0b49f1a4c7))

### Features

- Add per-space roles, space-scoped storage keys and a configurable subject claim
  ([`d18e37c`](https://github.com/Krande/shelf/commit/d18e37cdacaac9ba31b5bda32735efe97dacaf6d))

- **admin**: Pre-provision a user from an email address
  ([`71b3585`](https://github.com/Krande/shelf/commit/71b3585a2009a010f9d1d6e70ac7cb85259c177b))

- **auth**: Add SHELF_DEV_LOGIN_ROLE so local dev has an admin
  ([`4a8857e`](https://github.com/Krande/shelf/commit/4a8857e47c57a2ba2120f35edab520cb8b5db27a))

- **cli**: Add a command-line client for the REST API
  ([`228bec6`](https://github.com/Krande/shelf/commit/228bec609d9b72fb058bf84332fbfb0f84a99679))

- **dev**: Run NATS and a background worker in the local stack
  ([`e631814`](https://github.com/Krande/shelf/commit/e6318145563da4f7785492c5992283e75828bfd0))

- **reader**: Deep-link an annotation with ?annotation=<id>
  ([`87041cd`](https://github.com/Krande/shelf/commit/87041cd46421769629b1b70b65557aad278d259c))

- **spaces**: Inherit another space, with standards, pinning and private notes
  ([`441a999`](https://github.com/Krande/shelf/commit/441a9991f54d7ab83d16262d647177c8dee59754))

- **spaces**: Let admins create shared spaces
  ([`ab724ef`](https://github.com/Krande/shelf/commit/ab724ef46bdae1c60f444b1f5b08a381031f1976))

- **spaces**: Pick members from a directory of registered users
  ([`2a304ab`](https://github.com/Krande/shelf/commit/2a304aba1f5852c8dc018f74959c250ba412a3c3))


## v0.4.0 (2026-09-15)

### Features

- Add admin/user roles and multi-account switching
  ([`41f5f5d`](https://github.com/Krande/shelf/commit/41f5f5d6adc824fc25a482798c36c5ba2b1de16d))


## v0.3.0 (2026-09-14)

### Features

- Verify dependencies at startup and add a real readiness probe
  ([`25077f5`](https://github.com/Krande/shelf/commit/25077f57677664f763aa15b76abc2bc6efe9789d))


## v0.2.0 (2026-09-14)

### Chores

- Bump dev host ports that are already taken
  ([`627cac4`](https://github.com/Krande/shelf/commit/627cac461b146002c75231edacfc86526a9e0327))

- Keep vite's output from killing the pump thread
  ([`b9889e8`](https://github.com/Krande/shelf/commit/b9889e84e2631476a52c2cb5e7bf26936d9afdf1))

- Let the browser upload straight to the dev bucket
  ([`407f11a`](https://github.com/Krande/shelf/commit/407f11a7d0e3db58c98d74067af83705916fab48))

- Sync the frontend lockfile to the released version
  ([`7a56236`](https://github.com/Krande/shelf/commit/7a56236a9f0315a091e58f41a2411feedba21400))

### Features

- **storage**: Allow presigning against a separate public S3 endpoint
  ([`0d025ee`](https://github.com/Krande/shelf/commit/0d025ee59202b6ef9353b66e0a83a6a5d19821d6))


## v0.1.0 (2026-09-08)

### Bug Fixes

- Make the local dev environment work from a fresh checkout
  ([`2cbbcdd`](https://github.com/Krande/shelf/commit/2cbbcdd5c9012802f4556163fc7d751b0bd4c2f3))

- Wait for the object store on the host before using it
  ([`0e2f01d`](https://github.com/Krande/shelf/commit/0e2f01d3ff468a404ede59bd0067e5a32a1ff915))

### Features

- Initial public release
  ([`278fabe`](https://github.com/Krande/shelf/commit/278fabedd3db55b89e364b7326b4216fdcb73082))

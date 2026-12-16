# Backend Contract (Canonical)

This document is the canonical HTTP contract between the DataM8 Python backend (`datam8-cli`) and the v2 frontend.
It describes this checkout and its pinned schema. For an installed release, read
this document at the matching version tag; the app's build manifest identifies its
bundled backend. See [connector development](connectors.md) for the Python interface.

## Startup and readiness

Electron starts the backend as a long-lived process:

```bash
datam8 serve --host 127.0.0.1 --port 0 --token <random>
```

When ready, the server writes exactly one JSON line to stdout:

```json
{"type":"ready","baseUrl":"http://127.0.0.1:<PORT>","version":"<cliVersion>"}
```

All non-readiness logs are written to stderr.

## Auth

- No auth required: `GET /health`, `GET /version`
- In the desktop launch above, all other endpoints require: `Authorization: Bearer <token>`.
- Implementation note: the CLI currently also accepts an omitted token, which disables
  authentication. Desktop launchers must always provide a non-empty token.

## Current v2 route surface

Solution, Base and Model JSON files are read and written as UTF-8; generated text
output and v1 migration output are also written as UTF-8 without a BOM. Before
loading a solution, the backend checks its `.dm8s` and the JSON files under its
configured Base and Model paths (including `.properties.json`). Files that cannot
be decoded as UTF-8 are converted from Windows-1252 after JSON validation and
atomically replaced without retaining backup files. UTF-8/ASCII files remain unchanged;
plugins, templates, Python files and existing output are outside this conversion.
Conversion failures identify the affected path and stop loading.

The current `create_app().openapi()` exposes these domains (no `/api` prefix):

- `GET /health` (204), `GET /version` (`schemaVersion`, `appVersion`), `GET /config`.
- `GET|PATCH /solution`, `GET /solution/full`, `POST /solution/new-project`.
- `GET /entities`, `GET|PUT|PATCH|DELETE /entities/{locator}`, `PUT /entities/clone`,
  `POST /entities/rename`, `POST /entities/move`, `POST /entities/move-single`.
- `POST /model/save`, `POST /model/reload`, `GET /model/unsaved`.
- `POST /model/generate`: optional body `{ "target": "...", "cleanOutput": true,
  "payloads": [] }`; synchronous response `{ "target": "...", "outputPath": "...",
  "message": null }`. Uses the currently loaded solution. With `cleanOutput`,
  the generator clears the output directory before rendering. It writes files
  directly, so a failed run can leave partial output and does not restore old files.
- `/functions/*` for function retrieval, creation, updates, deletion and moves.
- `GET /plugins`, `POST /plugins/reload`, `GET /plugins/{plugin_id}` and its
  `/ui-schema`, `/data-type-mappings`, `/connection-properties` subpaths.
- `POST /secrets/check`, `PUT /secrets/set`.
- `/sources/*` for connection checks, navigation, metadata, preview, import and compare;
  see the source section below.

The implemented route surface is authoritative. Workspace selection in browser
mode reads the solution bound at server startup; entering another path does not
switch workspaces.

`POST /solution/new-project` creates an empty solution through the backend and
returns `{ "solutionPath": "..." }`. It accepts an absolute `saveDir`, a
`solutionName`, and optional initial solution settings (`basePath`, `modelPath`,
`pluginsPath`, `diagramPath`, and `generatorTargets`). The backend validates the
settings and creates the referenced directories and default Base entities before
returning. `schemaVersion` is managed by the backend.

## Atomic schema refresh

Post a nonempty `items` array to `/model/patch-batch` to update existing model entities:

```json
{"items":[{"locator":"modelEntities/Core/Customer","expectedId":123,"patch":{"description":"Refreshed"}}]}
```

Each locator must be distinct. Supply one or more of `attributes`, `description`,
`properties` and `sources`; absent fields remain unchanged. The optional
`expectedId` guards against applying a refresh to a different entity at the same
locator. The backend rejects invalid metadata, including unresolved properties,
and refuses to commit on top of existing unsaved edits or changed files. Success
returns 204 after one journaled model save. A failed batch leaves no new pending
patches; reload before retrying if the solution changed outside the backend.

## Desktop workspace switching

`serve --workspace-switch` opts a token-authenticated, loopback server into desktop
workspace switching. Without this flag, workspace management returns 403 and the
startup-bound browser behavior remains unchanged. The initial solution is still
loaded at server startup; switching does not start a second interpreter.

- `GET /workspace` returns `{ "workspaceId": "...", "path": "..." }`.
- `POST /workspace/open` accepts `{ "path": "absolute/path/to/solution.dm8s" }`
  and returns the same envelope after successful activation. Opening the active
  path is idempotent. Non-absolute paths and non-`.dm8s` files return 400.
- Requests in this mode, except health, version and `GET /workspace`, must supply
  `X-DataM8-Workspace` with the workspace ID they were created for. A missing or
  stale ID returns 409 before accessing workspace state. The open request carries
  the old ID; a successful switch returns a new ID.
- Workspace operations are serialized through response completion, including
  save, import, generation and switching. A switch with unsaved model changes
  returns 409. Consumers must flush editor autosaves before opening another path.
- Candidate model and plugin manifests are loaded before activation. Load failure
  restores the prior model, paths, plugins and secret scope and keeps its ID.
  A successful switch releases references to old model/plugin state and clears
  modules owned by the plugin/target loader and generation registrations.
  Existing process modules shadowed by a local module are restored. Plugin reload
  validates all manifests before replacing the registry and reloads local code.

Electron updates its active path and renderer workspace ID only after success.
Requests and responses belonging to an earlier workspace must not update the new
editor. Runtime configuration changes and process failure may require a restart.

## Entity and function invariants

- Model and folder entity IDs are assigned centrally by the backend on create,
  clone, source import and migration, uniformly in `1..9007199254740991`,
  independently of the solution's highest ID. Implicit folders use the same
  allocator. New IDs avoid IDs already used by either entity type.
  Create ignores a supplied ID; the returned wrapper's `entity.id` is authoritative.
  Updates may include the unchanged ID but cannot change it. Rename/move preserve it.
  Loading (including lazy load/reload) and saving reject duplicate IDs within each
  entity type and IDs outside that range. Duplicate errors identify the ID and
  affected locators. Existing valid IDs are retained, including historical overlap
  between model and folder IDs. Solution repositories must run
  `datam8 validate --solution <solution.dm8s> --json` as a required merge check on
  their merged solution state; independent branches cannot reserve each other's IDs.
  Multiple creates use the regular entity endpoint followed by `/model/save`.
- `PUT /entities/{locator}` accepts an optional `sourceFile` query parameter for
  Attribute Types, Data Types, Data Sources, Data Source Types, Data Products,
  Zones, Properties and Property Values. It selects the existing collection JSON
  to append to when `/model/save` runs. Relative paths start at the solution
  directory and must resolve inside its configured Base directory, refer to an
  existing JSON file, and contain the same entity type as the locator. Invalid
  targets return 400 before changing model state. Without `sourceFile`, creation
  retains its existing default file placement. The entity body and response are
  unchanged; `sourceFile` is not an entity field.
- Entity rename uses `POST /entities/rename`; model entities and folders use
  `POST /entities/move`. A move or rename that maps a model entity or folder
  to its own metadata file returns `409` before changing the model. This includes
  case-only renames on case-insensitive file systems.
- Renaming a Base item preserves its existing source JSON file, including custom
  filenames and locations. Changing a Property Value's property also preserves
  that file: the final locator folder denotes its property, not a disk directory.
  Its property field and assignment references change with the locator.
  Other locator folder changes remain explicit moves.
  Property Values are identified by both property and value name when saving.
- Folder moves include the complete subtree and rebase entity, metadata and
  function paths, including the source folder's own `.properties.json`. Folder
  metadata keeps its ID and assignments; its name and relative `path` follow the
  destination. Save metadata under the current name before requesting a rename.
  Saving removes obsolete metadata files and cleans up empty source directories;
  unrelated files keep their source directories in place.
  Function files move in the same save as the entity or folder metadata. Until
  save, the previous files remain readable. Saving a deleted folder also removes child functions.
  Cleanup removes empty directories below the configured Model or Base root,
  including external roots. The roots themselves and their parents are preserved.
- Function source paths resolve from their entity JSON directory, including
  paths such as `../Shared/normalize.py`. Existing absolute references remain
  readable. Source writes use the resolved model and base directories as their
  boundary, including when those directories are configured outside the solution.
- `POST /functions/{modelEntityId}` accepts `{ "stepNo": 1, "name": "Clean",
  "source": "clean.py", "sourceCode": "..." }`; it creates the transformation and
  source file, or converts a matching non-function step in place, then persists the
  selected entity. New sources must be relative `.py` paths within the model or
  base directory. An existing file is never overwritten.
- `DELETE /functions/{modelEntityId}/{stepNo|name}` removes the selected transformation,
  persists that entity and deletes its local source file only when no remaining function
  references it. Reference checks recognize legacy paths. Pending changes to other
  entities remain unsaved.
- `GET /solution`, the solution in `GET /solution/full`, and the `PATCH /solution`
  response preserve the path strings stored in the `.dm8s` file.
- Solution creation accepts internal, parent-relative and absolute settings paths.
  Relative paths use the descriptor directory. Initialization uses existing base
  metadata as supplied and leaves existing plugin, template and output directories intact.
- `PATCH /solution` merges a partial update into the descriptor and validates the whole
  result, including loading the candidate model, before replacing the descriptor.
  A supplied `generatorTargets` list replaces the existing list.
  Paths are written as supplied, and existing relative or absolute output paths remain
  supported. `schemaVersion` is managed by migrations. The API reloads the active
  solution after a successful update and returns 409 when model changes are pending.
- A bare function filename first resolves beside the entity JSON, then in its
  same-named subdirectory for older solutions. Renaming an entity keeps function
  files in place and persists an explicit relative path when that fallback was used.
  A create or move that would redirect another transformation away from a legacy
  file returns HTTP 409, even with `force`. Saving rechecks persisted references
  under the solution lock, including references added since the move was staged.
- Saving deleted entities also deletes their referenced local function files that
  no surviving entity uses. Missing files are tolerated; shared files, sources
  outside the entity directory and unrelated files are retained. Rename/move copies
  count as surviving entities. Only empty directories are removed afterwards.
- One model save journals its affected JSON and Function files. A write failure
  restores those files. Loading the same descriptor recovers an interrupted save
  from its journal, using the configured Model and Base roots. Directory cleanup
  runs after the save has committed.
- The lock coordinates DataM8 processes on the same host when they use the same
  resolved descriptor and system temporary directory. Concurrent writes to shared
  Model or Base directories through different descriptors are unsupported.
  Nested descriptors resolve relative paths from their own directories and can
  reference shared files. File fingerprints detect changes before a save.
  External editors can still write independently of the lock.
- A save or Function write returns `409` (`conflict`) when an affected file or
  the loaded solution descriptor changed on disk. `details.files` identifies the
  conflicting paths. Reload the solution and reapply the changes before retrying.
  Base renames and moves that rewrite references also check for changes in the
  set of model and base JSON files. Single entity and folder moves validate all
  targets before marking any entities changed. A collision preserves pending edits.
- Function move requests stage the new path for the next `/model/save`. A source
  still referenced after the save is kept. The destination must be under the
  configured model or base directory. A new move destination must end in `.py`
  both as supplied and after link resolution. Even with `force`, a move cannot replace a
  source used by another transformation, including one on the same entity.
  Function source updates replace the file atomically and leave pending model
  changes unsaved. Updates return `409` when the path is the source or destination
  of a pending move on any entity. Commit the move with `POST /model/save` before
  retrying the update.
  A normal `POST /model/reload` also returns `409` while a move is pending.
  `POST /model/reload?force=true` discards it.
- `POST /model/generate` reads the active in-memory model. With a pending Function
  move, `get_function()` reads the old source and reports the staged destination.
  Payloads that open the new path on disk need the move saved first.
- Clean generation rejects output paths that could replace the solution or its
  model, base, plugin, diagram, generator source or Git directories. Dedicated
  internal and external output directories are supported. Cleanup removes nested
  symbolic links and Windows junctions without deleting their targets. Payloads
  control their own file paths and can write outside the output directory,
  regardless of `cleanOutput`.
- Existing direct or legacy source files cause a create conflict. The existing
  contents and transformation stay as they were.
- Built-in plugin IDs use `builtin:*`, for example `builtin:SQLServer`.
- Preview requires the plugin capability `previewData`.

## Source import and refresh

- The local CSV builtin treats `path`, `protocol` and `authMode` as connection
  fields, not Polars reader options. Navigation, metadata and preview do not
  consume or mutate the saved connection configuration.
- Source UI behavior is independent of plugin IDs and authentication modes.
  `GET /sources/{data_source}/capabilities` returns connection-specific booleans
  `listSource`, `metadata`, and `previewData`. The optional plugin hook
  `get_source_capabilities()` defaults to implemented methods and manifest capabilities;
  plugins may narrow these for the configured connection. Preview enforces this result.
- Navigation returns `name`, `type`, and an opaque `sourceLocation` for every item.
  `SCHEMA`, `CONTAINER`, and `DIRECTORY` are navigable; other types are selectable.
  All hierarchy levels follow the same rules. Explicit plugin handles and
  `sourceOverride` values are preserved. The backend adapts legacy rows containing
  only `schema`, `container`, or `object`; clients do not construct or parse handles.
- Metadata responses retain `count` and `items`, and add `object` (the existing
  `SourceObject`), the requested `sourceLocation`, and optional `sourceOverride`.
  Clients use the object name and metadata rather than interpreting the handle.
- A non-null import-description entity is authoritative, including display names,
  attributes, sources, relationships, and transformations. Clients may override
  explicitly edited wizard values and the target name/ID, but do not re-map supplied
  types or reconstruct sources. A null entity retains the metadata/mapping fallback;
  it does not trigger backend type resolution. The fallback uses supplied handles
  and source overrides, without connector-specific syntax.
- Builtins include `builtin:OdcsFile` (offline local ODCS 3.2.0 metadata, no preview)
  and `builtin:DatabricksUnityCatalog` (UC metadata and SQL preview).
  See [configuration](builtin-sources.md).
- ODCS contract files are navigable `CONTAINER` entries; directories remain
  `DIRECTORY`. Selected schema objects retain their opaque `<file>#<schema>` handle.
- ODCS supplies `get_sources()` so its import description includes resolved target
  types, business names and the technical object name as a suggested entity name.
  The selected target locator still determines the imported entity name. Plugins
  inheriting `get_sources() -> None` keep their existing import path.
- Source metadata retains its existing schema: `dataType` is the source type.
  ODCS uses `physicalType`, or the declared `logicalType` when no physical type exists.
  Business names enrich existing model fields; no metadata hook overrides target types.
  Plugins may split physical type parameters into length/precision/scale metadata or
  retain parameterized type strings. The backend preserves the supplied source type
  and does not parse dimensions out of it. Dataframe metadata uses `numericScale`;
  serialized `SourceField` currently retains its legacy spelling `numbericScale`.
- Import and complete refresh translate types exclusively using persisted mappings.
  Data Source mappings take precedence over Data Source Type mappings. Each level
  matches the complete type first, then its base type (`DECIMAL(18,2)` matches
  `DECIMAL`, and `STRUCT<...>` matches `STRUCT`). Matching ignores case and surrounding
  whitespace; duplicate keys within one level are rejected. Lookup normalization
  never changes metadata or source types stored in source mappings.
- Missing mappings fail with source, object, column and type context. There is no
  plugin-resolver fallback, implicit canonical-type acceptance or default target.
  Backend import and complete refresh require exactly one Attribute Type whose
  `defaultType` equals the mapped target type and whose `isDefaultProperty` is true.
  No additional Data Types existence lookup is performed by this translation path.
  Clients receiving a non-null import description retain its attribute types.
  The frontend metadata-only path uses the same saved mappings but assigns `Regular`;
  it does not run backend default Attribute Type selection. Source-only refresh does
  not translate target types. Plugin mappings are suggestions copied into the solution
  at binding time, not a runtime substitute for the saved configuration.
- Explicit short builtin IDs alias their canonical `builtin:*` IDs. A data source type
  still requires an explicit `pluginId`; no binding is inferred from its name.
- Plugins may implement `get_sources(source_location)` and return a list of dictionaries
  with `sourceLocation`, `sourceName`, and `targetName` keys. Optional keys are
  `sourceAlias`, `sourceProperties`, `mappingProperties`, `sourceDataType`, and
  `metadataLocation`. A row's `metadataLocation` overrides the selected import handle
  for that external source.
- `sourceProperties` are assigned to the `ExternalModelSource`; `mappingProperties`
  are assigned to the corresponding `SourceAttributeMapping`.
- `sourceProperties` may be supplied on any one row for a source or repeated with the
  same value on its rows. Conflicting values for the same source are rejected.
- A returned list is authoritative for external sources and mappings. Rows are
  grouped by `(sourceLocation, sourceAlias, metadataLocation)`; omitted source columns
  are not mapped.
- Metadata field names describe target attributes. On import and complete refresh,
  every `targetName` must match a metadata field name; invalid targets are rejected
  before the model is changed. Source-only refresh does not read attribute metadata.
- Returning `None` keeps the default one-source, one-column mapping derived from
  `get_table_metadata()`.
- Complete refresh adopts the entity description from source metadata. Identical
  descriptions from multiple sources are accepted; missing descriptions are ignored
  when another source supplies one. Conflicting descriptions are rejected. If all
  external sources have no description, the existing description is cleared.
  Entities without external sources and source-only refresh retain their description.
- Complete refresh updates source-owned attribute metadata (data type, description,
  business-key flag and supplied properties), while preserving local expressions,
  display names, history, units, refactor names and deletion markers. Existing
  attribute properties absent from metadata are retained; supplied values take
  precedence by property name. A custom attribute type is retained when the mapped
  data type has not changed.
- An attribute removed from an external mapping is retained if an internal source
  still maps to it. Unmapped, locally modeled attributes are also retained.
- Each imported `ExternalModelSource` may contain `metadataLocation`, the connector
  object used to describe its metadata. `sourceLocation` remains the data read location.
  Several sources may share one `metadataLocation`; refresh describes that contract once.
  Sources without `metadataLocation` continue to use `sourceLocation` for metadata.
- When `get_sources()` supplies definitions during refresh of a legacy source,
  the metadata handle used for that call is retained for subsequent refreshes,
  unless a row explicitly overrides it. The `None` fallback does not add a handle.
- Complete refresh combines distinct attributes and entity properties from every
  contract of the selected entity; conflicting definitions are rejected. A source-only
  refresh replaces the external sources returned by authoritative `get_sources()`
  calls, including their properties and mappings.
- `GET /sources/{data_source}/locations/import-description?source_location=<handle>`
  returns `{ "entity": null }` when the connector does not provide `get_sources()`, or a
  generated `ModelEntity` when the plugin supplies `get_sources()`. The endpoint does not
  save the entity.
- `GET /sources/compare?locator=<locator>` performs the complete refresh and remains
  the default.
- `GET /sources/compare?locator=<locator>&mode=sources-only` refreshes only external
  sources and mappings. Entity attributes, properties, transformations, and
  relationships remain unchanged.

## `GET /solution/full` payload

- `solution`: parsed solution metadata.
- `base_entities`: typed base entity wrappers (`entity` contains the typed entity).
- `empty_base_collections` lists valid empty base collections with `entityType` and
  `sourceFile`. Like the other collections it reflects the loaded model. Adding
  the first row hides the entry, and saving the last row's deletion restores it
  if the schema permits an empty list. External edits appear on reload.
- `model_entities`: model entity wrappers; `locator` is a locator object.
- `folder_entities`: folder entity wrappers from the loaded model.

## Folder metadata integration

Folder metadata is a direct object in `Model/**/.properties.json`. Use the typed
folder locator with `/entities/{locator}`, then `/model/save` to persist changes.
See the pinned schema's `schema/folder.json` for fields.
Creating a folder writes its metadata inside that folder, for example
`folders/Raw/Sales` saves to `Model/Raw/Sales/.properties.json`, so a subsequent
reload retains the same folder locator.

The backend validates that a module belongs to the selected product. Folder
properties inherit down the chain; a child overrides a parent by property name.
Product/module context inherits from the nearest applicable ancestor. The UI
displays the effective context while editing the local folder's own values.

## Response contract

- All JSON responses are object payloads with stable top-level fields per endpoint.
- No endpoint returns a bare JSON array or untyped ad-hoc dictionary contract.
- `204 No Content` is used for mutation endpoints that intentionally return no body (e.g. secrets upsert/delete).

### Typing policy

- Stable and workflow-critical fields are exposed via explicit typed response models.
- Plugin-/connector-driven payloads with intentionally dynamic shape remain open objects to avoid over-constraining connector implementations.
- Dynamic sections are still wrapped in typed top-level response envelopes to keep endpoint contracts stable.
- Locator fields in model/folder payloads are typed objects:
  - `entityType: string`
  - `folders: string[]`
  - `entityName: string | null`

## Implementation notes (non-contract)

- Route implementation is split under `src/datam8/api/routes/` and composed in its
  `__init__.py`; `src/datam8/api/app.py` creates the app and CORS-wrapped server.

## Change policy

Contract changes must include:

- updates to this document,
- coordinated backend + frontend changes,
- integration tests for affected flows.

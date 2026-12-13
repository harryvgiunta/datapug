# Trace a dbt model or column

[User guide](../GUIDE.md)

Use **Lineage** to answer two questions: *Where does this come from?* and *What else uses it?* You can trace a project without building a model or reading database rows.

## Inspect the active file

Open a dbt SQL file, then choose **dbt → Lineage** or `\dbt-lineage`.
The narrow inspector shows the model name and layer, direct **Upstream**, its
**Columns**, and direct downstream models and exposures. Each section collapses.
**Enter** on a resource opens its authored file; hover for its qualified name.

Tests do not crowd Downstream. **Tests (N)** is collapsed initially; expanding it
shows `column · test_type` or a model-level test. Column badges include **NN**
(not null), **UQ** (unique), **REL** (relationship), and **AV** (accepted values).
An unknown test status is not a pass. Types use compact labels: `date`, `int`,
`str`, `num`, `bool`, or `?` when unknown or not categorized.

Select a column to highlight its known origins and consumers and jump to its
authored definition when a location is available. Diagnostics and project index
notes stay in **Problems**, reachable from the inspector's Problems button.

## Open the graph

Choose **Open Graph**, press **G** in the inspector, or **Alt+L** in the workspace.
The **Lineage** editor tab keeps SQL drafts intact. Click the SQL tab to return;
closing the graph does not close the SQL file.
If the current file has no lineage of its own, or no dbt file is open, **Open Graph**
still shows the project's indexed resources. Check **Problems** for indexing warnings.
Switching SQL tabs and returning to Lineage keeps your dragged card positions,
pan, zoom, focused node, and column trace for the current project and source.
Dragged cards keep their positions across filters and restarts for that project and
source. **Reset layout** returns all cards, including hidden cards, to automatic placement.

The graph flows left to right. The selector accepts `model`, `+model`, `model+`,
`+model+`, bounded forms such as `2+model+1`, and `All`. These are literal names
and depth operators, not dbt's complete wildcard/set-expression language.
Use a qualified identity when a name is ambiguous. **Tests**, **Sources**, and
**Exposures** control visibility; **Columns** expands the column lists.

**Inspector** follows the focused card. Drag its left edge to resize it. In a narrow
terminal it overlays the graph. Select a dependency to navigate, or a column to trace it.

**Focus** isolates one card. Click its left **[+N]** to show direct upstream nodes or
its right **[+N]** to show direct downstream nodes. Repeat on another card to follow a
branch. **[−N]** collapses it; shared nodes stay visible if another open branch reaches
them. **Back** returns to your selector and filters.

**Failed**, **Stale**, **Modified**, **Impacted** and **AI pending** narrow the display
within the selector. Multiple filters show matches for *any* active filter. Stale
includes successful runs on older revisions and overdue sources. **Clear filters**
restores the selector. Exploring a branch can temporarily reveal extra context.
Filtering does not change your dbt multi-selection. Check the hidden selection count
or use **Clear selection** before resolving a new execution scope.

**Create Downstream Model** and **Create Exposure** use the card you opened
the menu on. If that card is part of a multi-selection, the menu shows the
selection size and how many cards are hidden. Eligible hidden resources are
included in the starter SQL or exposure dependencies. Opening Create on a
different card uses only that card and keeps your selection intact.

| Key | Action |
| --- | --- |
| **H / Left**, **L / Right** | Focus a connected upstream/downstream node |
| **J / Down**, **K / Up** | Cycle siblings in the rank, or columns in an expanded card |
| **Enter** | Open the focused resource's authored file |
| **C** | Expand/collapse the focused card's columns |
| **A** | Open actions for the selected column on an expanded model card |
| **T** | Enter/exit column trace mode |
| **I** | Show or hide the graph inspector |
| **Z** | Focus the current card or return to the previous view |
| **U**, **D** | Toggle the current card's upstream or downstream branch |
| **M**, **Shift+F10** | Open Actions; Right or Enter opens a group, Left or Escape goes back |
| **/** | Fuzzy node search; Enter centers the match |
| **F**, **0** | Fit graph, reset zoom |
| **+ / −**, **Shift+arrows** | Zoom, pan |
| **Escape** | Back out of a menu, popup, trace, inspector, focus or filter, then close Lineage |

Drag to pan; wheel/trackpad pans, and Ctrl+wheel zooms. Names retain priority
over badges and have full-name tooltips. The canvas renders the viewport rather
than mounting a widget for every card.

Double-click a model or source card to **Show** its authored SQL or YAML in a
read-only floating window without replacing your editor page. **Edit** opens the
full editor inside Lineage. **Show diffs** shows the card's file, column changes,
or downstream impact. If nothing changed, you stay in Show with a status message.
For shared YAML, a file diff can include changes to other entries in that file.
Choose **Project Diff Overview** in the card's evidence menu for the whole comparison.
Escape from a comparison returns to Show; Escape again returns to the graph.
Menus, completion, and Find close before the floating editor does. Your draft stays intact.

## Apply AI changes without leaving Lineage

Cards with pending AI edits show **[AI]** when collapsed and **[Apply]** when expanded. Click **[Apply]** to apply just that resource. In a shared YAML file, applying `raw.t1` leaves `raw.t2` pending even when the two tables were added together. Changes to a model's own SQL take priority over its YAML documentation.

For proposed tables without cards, use **Apply AI…** on the graph toolbar and choose the entry. **Apply File** explicitly applies all remaining edits in that file. Use it for shared settings or YAML that cannot be separated safely.

Double-click a card or choose **Show** to preview the file. **Escape** leaves the edits pending. Applying a proposal writes the selected changes. If the assistant already wrote the file, applying accepts those changes without rewriting it. The file stays locked while other written edits await review. Other files and your current editor page stay in place.

## Follow a column

Click a card's column, or expand it with **C**, select a column, and press **T**.
The canvas expands the relevant cards, dims unrelated branches, and connects
the precise known column ports. The trace bar has clickable hops; branches are
shown as branches rather than pretending to form a single path. Transformation
details distinguish passthrough, renamed, derived, and aggregated values.

**Actions** on a focused node (or right-click) groups the available dbt scopes
under **Build**, **Run** and **Test**. It also offers **Open SQL**, **Open in Split**,
**Query Built Relation**, **Compile & Preview Current Draft**,
**Document Model**, test/unit-test/exposure creation, model rename/move/delete,
failure investigation when a run failed, and **Copy ref**/**Copy source**. Split shows
the real editor alongside the graph. Preview opens a native `SELECT * … LIMIT 100`
draft; it does not execute it. Builds use the existing guarded dbt runner and
require saved selected drafts. F5 and SQL-run shortcuts do not execute the SQL
hidden behind a full graph tab.

If you change the workspace's dbt project while a page from the previous project
is open, its graph still follows that page. You can inspect and navigate its
files, but project actions such as Move, Create and Build are unavailable. Open
a file from the configured project or switch the project back before using them.

For a SQL test or standalone unit-test YAML file, choose **Delete Test File…** from
the test node's **Actions** menu or the open file's **Actions** menu. **Project Actions →
Delete Test File** lets you select a file without opening it. Review the full path,
then confirm: deletion removes the entire file, including all tests it defines.
Linked Pages remain as unlinked drafts. Shared schema YAML and fixture files are
protected; edit their entries instead. Deletion never runs tests or changes database objects.

## Add a test to a model column

1. Expand the model with **C** or turn on **Columns**. Hover over the column and
   click the **⋮** that appears at the end of its row. Clicking the name still
   traces the column. With the keyboard, select the row with **Up/Down** and press **A**.
2. Choose **Add Test…**. Scroll through the built-in tests, your project's generic
   column tests and those from installed packages. Use **Up/Down** and **Enter** to
   choose, or **Escape** to go back and **Escape** again to close the menu.
3. Choose a test. If it needs no arguments, such as `not_null` or `unique`, DataPug
   saves it immediately to that column in the model's properties YAML. If arguments
   are required, **Add Column Test** opens with the column and test already selected.
   For `accepted_values`, separate values with commas. Use double quotes to keep
   a comma inside one value: `pending, "paid, in full"` adds two values. Double
   a literal quote inside a quoted value: `"say ""hi"""` means `say "hi"`.
   Choose **Preview YAML**, then **Apply**.

Adding a test does not run dbt or execute SQL.

## Multi-select, execution scope, diffs, and row influence

- **Multi-select & authoritative scope:** Press **Space** or **Shift+click** nodes to select several resources, then open **Execution Scope (`dbt ls`)** to preview the exact nodes (including indirect tests and `--exclude` rules) that dbt itself will execute before running.
- **Diff & impact overlays:** Overlay Git changes, branch comparisons, or pending AI edits directly on the graph to see added, modified, deleted, and downstream-impacted models and columns.
- **Run & freshness badges:** Recent run pass/fail/stale states and `dbt source freshness` statuses appear on cards, with direct jump-to-investigation actions on failed nodes.
- **Row/filter influence:** Toggle **Influence** to inspect join fanout risks, filters, and grain-changing aggregations separately from value-origin column edges.

## Read partial evidence

Lineage uses current drafts, the cached catalog, and matching optional manifest
metadata. It never runs dbt or reads warehouse rows while navigating. Unsupported
or ambiguous SQL and dynamic references can leave gaps. No known consumer is
not proof that none exists elsewhere; unknown types remain unknown. `count(*)`
counts rows and does not invent a value edge from a particular column.

Column analysis is bounded around the active/focused model. **Partial column
evidence** means the shown trace is not complete; focusing another card requests
nearby offline evidence. Model-level scope is independent of that column budget.
Files changed outside DataPug? **dbt → Files → Refresh** refreshes the project and,
when connected, the catalog; it does not run dbt or your draft.

## Review the impact of a change

1. Open the model you are changing and use `\dbt-impact`.
2. Pick a local baseline `manifest.json` and choose **Compare metadata**. Compare the draft's outputs and declared columns with the baseline, then review the downstream resources and tests listed for each.
3. Check **Coverage** before deciding what to test. Missing metadata is not evidence that a change is safe.

This comparison does not read rows. **Authorize both reads** is a separate PostgreSQL action: it scans two verified, already-built relations using a common, unique, non-null key. Its counts describe the current tables, not an unbuilt draft or a historical snapshot.

Need to find where a particular row was lost or duplicated? [Investigate a failed data test](investigate-tests.md). For a warning on the open file, [jump to the problem](dbt-editor.md#jump-to-a-problem).

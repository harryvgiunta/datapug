"""Only indexed documentation names belong in the raw dbt YAML editor."""
import asyncio

import pytest

from datapug.tui.app import DataPugApp
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, workspace

pytestmark = pytest.mark.intellisense


def test_raw_linked_yaml_uses_description_provider_only(tmp_path):
    root = project(tmp_path)
    put(root, 'models/orders.sql', 'select 1 as id')
    put(root, 'models/terms.md', '{% docs order_term %}\nOrder terminology.\n{% enddocs %}\n')
    path = 'models/schema.yml'
    content = ('version: 2\nmodels:\n  - name: orders\n'
               '    description: "The {{ doc(\'ord_old\') }} entry."\n'
               '    meta: {note: "SELECT"}\n')
    put(root, path, content)
    app = DataPugApp(workspace(tmp_path))

    async def scenario():
        async with app.run_test(size=(145, 50)) as pilot:
            await open_home(app, pilot, root)
            # SQL's editor-local mute does not disable offline documentation completion.
            app.editor.focus()
            await pilot.press('escape')
            app.open_dbt_file(str(root), path)
            await feedback_ready(app, pilot)
            editor, palette = app.editor, app.palette
            editor.focus()
            editor.move_cursor(editor.document.get_location_from_index(content.index('ord_old') + 3))
            await pilot.press('ctrl+space')
            assert palette.suggestions_visible and palette.view.labels == ['order_term']
            assert not palette._eligible(ai=True)
            await pilot.press(app.session.completion_keys['completion_accept'])
            assert editor.text == content.replace('ord_old', 'order_term')
            await pilot.press('ctrl+z')
            assert editor.text == content

            editor.move_cursor(editor.document.get_location_from_index(content.index('SELECT') + 3))
            await pilot.press('ctrl+space', 'f4')
            assert palette.view is None and palette._ai_task is None
            app.action_toggle_yaml_form()
            assert app._yaml_form_page is not None and not palette.raw_dbt_yaml()
            app.action_toggle_yaml_form()
            assert palette.raw_dbt_yaml()
            app.set_dbt_enabled(False)
            assert not palette.raw_dbt_yaml() and not palette._eligible()
            assert not app.session.history and not app.session.source_connected()

    asyncio.run(scenario())
